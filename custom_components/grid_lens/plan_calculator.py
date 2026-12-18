"""Plan calculator for comparing electricity costs."""
from __future__ import annotations

import logging
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.helpers.entity_registry import async_get as async_get_entity_registry

from .battery_optimizer import BatteryOptimizer
from .cap_periods import CAP_PERIOD_DAYS, cap_allowance, cap_bucket
from .subhourly_energy_archive import SLOT_MINUTES as _ARCHIVE_SLOT_MINUTES
from .retailer_plans import (
    plans_from_api_data, versioned_plans_from_history, build_rate_caps,
    build_conditional_credits, slot_calendar_day_index, RetailerPlan, PlanFromData,
    rate_time_ranges, tier_time_ranges, declared_tier_keys,
    format_window_range, cap_label_base, local_tz, blended_hour_rate,
)
from .const import (
    DOMAIN,
    CONF_ENERGY_SENSOR,
    CONF_SOLAR_SENSOR,
    CONF_GRID_EXPORT_SENSOR,
    CONF_IMPORT_PRICE_SENSOR,
    CONF_EXPORT_PRICE_SENSOR,
    CONF_HAS_BATTERY,
    CONF_BATTERY_CAPACITY,
    CONF_BATTERY_MAX_CHARGE_RATE,
    CONF_BATTERY_MAX_DISCHARGE_RATE,
    CONF_BATTERY_EFFICIENCY,
    CONF_BATTERY_SOC_SENSOR,
    CONF_BATTERY_CHARGE_POWER_SENSOR,
    CONF_BATTERY_MIN_SOC,
    CONF_BATTERY_MAX_SOC,
    CONF_MIN_EXPORT_PRICE,
    CONF_DEFERRABLE_LOAD_SENSORS,
    CONF_DEFERRABLE_LOAD_MAX_KW,
    CONF_DEFERRABLE_LOAD_SOC_SENSORS,
    CONF_DEFERRABLE_LOAD_SOC_MAX_PERCENT,
    CONF_DEFERRABLE_LOAD_SOC_CAPACITY_KWH,
    CONF_DEFERRABLE_LOAD_SWITCHES,
    CONF_DEFERRABLE_LOAD_SETPOINT,
    CONF_DEFERRABLE_LOAD_MIN_CURRENT,
    CONF_DEFERRABLE_LOAD_PHASES,
    CONF_DEFERRABLE_LOAD_VOLTAGE,
    CONF_DEFERRABLE_LOAD_CONTROLLED_LOAD,
    CONF_DEFERRABLE_LOAD_CL_IN_AGGREGATE,
    CONF_DEFERRABLE_LOAD_DUMMY_NAMES,
    CONF_DEFERRABLE_LOAD_DUMMY_KWH,
    CONF_DEFERRABLE_LOAD_DUMMY_CONTROLLED_LOAD,
    CONF_DEFERRABLE_LOAD_DUMMY_CL_IN_AGGREGATE,
    CONF_HAS_DEMAND_TARIFF,
    CONF_NETWORK_TARIFF_CODES,
    CONF_POSTCODE,
    CONF_STATE,
    parse_network_tariff_codes,
    DEFAULT_DEMAND_WINDOW_HOURS,
    DEFAULT_MIN_CHARGE_CURRENT_A,
    DEFAULT_SUPPLY_VOLTAGE,
)
from .entity_lookup import resolve_device_name, async_get_energy_dashboard_names

_LOGGER = logging.getLogger(__name__)

_CANONICAL_DEMAND_DAY_SPECS = ("all", "weekdays", "weekends")


def _demand_days_predicate(days_spec: str | None, plan_id: str | None = None):
    """Day-of-week predicate for a legacy network-level demand window.

    A missing key legitimately defaults to 'weekdays' (matches the plan
    schema's own default). But a *present*, unrecognised value used to fall
    through to that same 'weekdays' default silently — indistinguishable from
    an intentional 'weekdays' plan. That's dangerous, not just wrong: the
    backend (gridlens-api) found a real case where its own window-derivation
    code produced exactly this shape (a day-set that's neither 'all' /
    'weekdays' / 'weekends', e.g. "every day but Monday") and this fallback
    would have silently mispriced it as Monday-Friday only, backwards from
    the days it actually covered (found 2026-09-26 tracing the
    import_gap/export_overlap plan_lint cluster; the backend now refuses to
    author such a plan, but this is defense in depth for any other path that
    could introduce one — hand-authoring, a future schema change).

    Logs an error (visible by default, not debug) and falls back to
    matching every day, on the reasoning that a demand charge silently
    UNDER-counted is worse to leave undetected than one shown as applying
    more broadly than intended — the loud fallback direction is the one a
    user or the owner is more likely to notice and report.
    """
    if days_spec is None or days_spec in _CANONICAL_DEMAND_DAY_SPECS:
        days_spec = days_spec or "weekdays"
    else:
        _LOGGER.error(
            "Demand window for plan %s has an unrecognised 'days' value %r "
            "(expected 'all'/'weekdays'/'weekends') — treating as 'all' "
            "rather than silently guessing; this plan's data needs fixing",
            plan_id, days_spec)
        days_spec = "all"

    def day_ok(weekday: int) -> bool:  # 0=Mon .. 6=Sun
        if days_spec == "all":
            return True
        if days_spec == "weekends":
            return weekday >= 5
        return weekday < 5  # 'weekdays'

    return day_ok


_ENERGY_DIVISORS = {"wh": 1000.0, "kwh": 1.0, "mwh": 0.001}


def energy_unit_divisor(hass, entity_id: str) -> float | None:
    """kWh divisor for an energy sensor's statistics (Wh → 1000), or None if unknown.

    Same startup race as power_unit_divisor below, for energy: within seconds of a
    restart a slow integration's sensor has no state yet, and the deferrable-load
    history read used to fall through to "it's kWh". On 2026-12-18 a Wattpilot meter
    (Wh) came out at 10,074 kWh/day on the first advisory solve after every restart —
    the EV's daily target was then clamped to "as much as the window allows" until the
    next refresh, and the new minimum-SOC driving forecast went to ~22,000 kWh. The
    entity registry keeps the unit across restarts. Unknown → None: the caller skips
    the device for this refresh rather than guessing a factor of 1000.
    """
    unit = ""
    state_obj = hass.states.get(entity_id)
    if state_obj:
        unit = state_obj.attributes.get("unit_of_measurement", "") or ""
    if not unit:
        try:
            from homeassistant.helpers import entity_registry as er
            entry = er.async_get(hass).async_get(entity_id)
            if entry is not None and entry.unit_of_measurement:
                unit = entry.unit_of_measurement
                _LOGGER.info("%s has no state yet; using registry unit %s", entity_id, unit)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Registry unit lookup failed for %s: %s", entity_id, exc)
    if not unit:
        return None
    return _ENERGY_DIVISORS.get(unit.strip().lower(), 1.0)


def power_unit_divisor(hass, entity_id: str) -> float:
    """Return 1000.0 if sensor reports in W, 1.0 if already kW.

    ⚠ Guessing wrong here is a 1000× error in every alternative-plan cost, so
    the unit is resolved from the entity registry when the live state isn't
    available yet — not silently defaulted.

    This whole calculation can run within a second of HA starting, before a
    slow-to-populate integration (MQTT, cloud-polled) has written any state.
    `hass.states.get()` then returns None. The original code fell through to
    1.0 in that case, treating a watts sensor as kilowatts: on 2026-08-21 this
    install logged "582810.2 kWh charged, 557721.9 kWh discharged" over 30 days
    (real values: 582.8 and 557.7). That inflated true-load feeds every
    alternative plan's LP, which is why comparison costs read ~$200,000/month
    while the current-plan figure — which uses metered import/export and never
    touches this path — stayed correct at $14.03.

    The entity registry persists a registered entity's unit across restarts and
    doesn't need the integration to have loaded, so it answers correctly during
    exactly the window that broke. If neither source knows, say so loudly rather
    than quietly picking a number.
    """
    state_obj = hass.states.get(entity_id)
    if state_obj:
        unit = state_obj.attributes.get("unit_of_measurement", "")
        if unit:
            return 1000.0 if unit == "W" else 1.0

    try:
        from homeassistant.helpers import entity_registry as er
        entry = er.async_get(hass).async_get(entity_id)
        if entry is not None and entry.unit_of_measurement:
            _LOGGER.info(
                "%s has no state yet; using registry unit %s",
                entity_id, entry.unit_of_measurement,
            )
            return 1000.0 if entry.unit_of_measurement == "W" else 1.0
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning("Registry unit lookup failed for %s: %s", entity_id, exc)

    _LOGGER.warning(
        "Cannot determine the unit of %s (no state, not in the entity "
        "registry) — assuming kW. If it actually reports W, every "
        "alternative-plan cost will be inflated 1000×.",
        entity_id,
    )
    return 1.0


# --- Bill-line tier keying -------------------------------------------------
#
# A bill line is one TARIFF TIER, not one rate value. Those are not the same
# thing: nothing stops a plan declaring two tiers at the same c/kWh, and real
# plans do. AGL Battery Rewards publishes three feed-in tiers — 28c evening
# peak (5-9pm), 3c morning peak (7-8am) and 3c off-peak (8am-5pm, 9pm-7am) —
# and AGL's own bill prints all three as separate lines.
#
# `_compute_bill_items` used to bucket by `round(rate, 4)` alone, so the two
# 3c tiers collapsed into one bucket and one rendered line, labelled with
# whichever tier the label dict happened to see last (export sort_order put
# off-peak last, so the morning window silently disappeared from the
# breakdown — found 2026-11-11 against the owner's real AGL bill). The money
# was never wrong: both windows price at the same rate, so the summed credit
# matched. The LINE was wrong, which is worse than it sounds — the bill
# breakdown's whole job is to be held up against the retailer's own PDF, and
# a line that under-describes its own window can't be ticked off against
# anything (CLAUDE.md, "Bill breakdown must match a real bill's layout").
#
# So buckets are keyed by `(tier_label, rounded_rate)`. A bucket with no tier
# identity — a blended rate straddling a window boundary in an LP schedule,
# a spot-priced period — keys as `(None, rate)` and resolves its label and
# window through the old rate-only maps, exactly as before.

def tier_key(rate, label: str | None = None) -> tuple:
    """The bucket key for one bill line: ``(tier_label, round(rate, 4))``.

    `label` None means "no tier identity available"; such a bucket falls back
    to rate-keyed label/window lookup via `tier_label_and_range`."""
    return (label or None, round(float(rate), 4))


def tier_label_and_range(
    key: tuple,
    tier_ranges: dict,
    rate_ranges: dict,
    rate_labels: dict,
    default_label: str,
) -> tuple:
    """Resolve one tier key to its ``(label, time_range)`` for display.

    The key's own label wins when it has one — it came from the matched rate
    definition, so it is the tier's real identity. Only an unlabelled bucket
    consults `rate_labels` (the rate-value-keyed maps: the display-breakdown
    probe, cap labels). `time_range` prefers the tier-keyed window string and
    falls back to the rate-keyed one, which is what a cap-split tranche
    ("… (after 10 kWh/day)") needs, since its label is minted at pricing time
    and is not a declared tier label."""
    label, rk = key
    rng = tier_ranges.get(key)
    if rng is None:
        rng = rate_ranges.get(rk)
    return (label or rate_labels.get(rk, default_label), rng)


def _unlabelled_leftover_keys(rate_labels: dict, bucketed: dict,
                              declared: set) -> set:
    """Rate-only keys from a rate-value-keyed label map that no tier key
    already covers, as ``(None, rate)``.

    Keeps the pre-tier-keying behaviour of rendering a line for a tier the
    `get_display_breakdown` probe (or a cap label) found but that this
    period's usage never touched — without double-rendering a tier that the
    plan's own rate definitions already declare, or that a bucket already
    holds energy for."""
    covered = {k[1] for k in bucketed} | {k[1] for k in declared}
    return {(None, rk) for rk in rate_labels if rk not in covered}


def sorted_tier_keys(keys) -> list:
    """Tier keys highest rate first, then by label, so bill lines land in a
    stable order that doesn't depend on dict insertion (two tiers sharing a
    rate would otherwise swap places between runs)."""
    return sorted(keys, key=lambda k: (-k[1], k[0] or ""))


class PlanCalculator:
    """Calculate and compare electricity plan costs."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the calculator."""
        self.hass = hass
        self.entry = entry
        self.energy_sensor = entry.data.get(CONF_ENERGY_SENSOR)
        self.solar_sensor = entry.data.get(CONF_SOLAR_SENSOR)
        self.grid_export_sensor = entry.data.get(CONF_GRID_EXPORT_SENSOR)
        self.import_price_sensor = entry.data.get(CONF_IMPORT_PRICE_SENSOR)
        self.export_price_sensor = entry.data.get(CONF_EXPORT_PRICE_SENSOR)
        # Household NEM state — used to resolve the AEMO regional reference price
        # sensor for market-linked (spot) plans when the plan doesn't name a region.
        self.state = entry.data.get(CONF_STATE, "NSW")
        # Whether the customer is on a network demand tariff. Only when True do
        # plans carrying a demand charge have it billed (see _compute_demand_charge).
        self.has_demand_tariff = entry.data.get(CONF_HAS_DEMAND_TARIFF, False)

        # Plan data fetched from API (plan_id → plan_data dict).
        # Set by the SSE handler before calling calculate_plan_costs.
        self.plan_data: dict | None = None

        # ── The usage seam ──────────────────────────────────────────────────
        # Every energy series in a comparison arrives through _get_usage_data.
        # Setting a source here replaces the recorder for ALL of them, which is
        # how a comparison runs off an uploaded paper bill with no HA history at
        # all (bill_source.BillUsageSource; see BILL_UPLOAD_COMPARISON_DESIGN.md
        # §2). Anything downstream of this — ranking, _compute_bill_items, the
        # caps, the LP, the charts, the What-If panel — is unchanged and does
        # not know the difference.
        #
        # It is NOT a complete substitution: battery actuals, price sensors and
        # AEMO RRP read the recorder or entity states directly and bypass this.
        # A synthetic entry must therefore leave the corresponding sensor fields
        # unset so those paths never run, and refuse the plans that need them
        # (that is what plan_filter below is for) rather than pricing them on
        # nothing.
        self._usage_source = None

        # Optional per-plan refusal hook: plan → reason string, or None to
        # price it. Used by the bill path to exclude plans a bill genuinely
        # cannot price (market-linked, demand, missing controlled-load rate)
        # with a reason the UI can show. A plan silently priced on missing data
        # does not vanish from the ranking — it tops it.
        self.plan_filter = None
        self.excluded_plans: dict = {}

        # {register: {rate, daily_supply_charge}} used ONLY where a plan holds
        # no controlled-load rate of its own. Normally None, and it must stay
        # that way on the live path: it is an assumption about a retailer's
        # pricing, not a fact about it. Only 24 of 588 NSW plans carry CL rates,
        # so for a CL household the comparison is otherwise unanswerable for
        # almost every plan — this exists so the user can opt into one assumed
        # rate and see the comparison, with every line that used it labelled
        # "(assumed)" and counted in `cl_assumed_plans`. See
        # bill_source.BillGates.cl_fallback.
        self.cl_rate_fallback: dict | None = None
        self.cl_assumed_plans: set = set()

        # The baseline every alternative plan's saving is measured against,
        # when the household's own plan cannot be priced from our plan data.
        # Normally None: the live path derives the baseline from actual metered
        # usage on the plan actually held, which is the right answer and must
        # never be replaced by a model (see CLAUDE.md, "Current-plan cost").
        #
        # A bill-sourced run sets it, because there the baseline is not a
        # calculation at all — it is the total the retailer printed, which is a
        # fact and strictly better than re-deriving it. It is also necessary:
        # the bill's own plan is frequently one of the plans we hold no
        # controlled-load rate for, so it gets gated out and leaves no baseline
        # at all. Without this, every "saves $X" figure was measured against a
        # fallback built from a hardcoded 1.342 $/day supply charge.
        self.baseline_total_override: float | None = None
        self.baseline_energy_override: float | None = None
        self.baseline_label: str | None = None

        # Plan version history for the analysis period, fetched from
        # /plans/history at the start of calculate_plan_costs. When present,
        # _get_plans() returns VersionedPlan wrappers so past intervals are
        # priced with the plan version in force at the time.
        self.plan_history: dict | None = None
        self._history_period: tuple | None = None  # (start_dt, end_dt)

        # Network operator definitions fetched from API (operator_key → operator_data dict).
        # Set by the SSE handler before calling calculate_plan_costs.
        self.network_operators: dict = {}

        # Battery configuration
        self.has_battery = entry.data.get(CONF_HAS_BATTERY, False)
        self.battery_capacity = entry.data.get(CONF_BATTERY_CAPACITY, 13.5)
        self.battery_max_charge_rate = entry.data.get(CONF_BATTERY_MAX_CHARGE_RATE, 5.0)
        self.battery_max_discharge_rate = entry.data.get(CONF_BATTERY_MAX_DISCHARGE_RATE, 5.0)
        self.battery_efficiency = entry.data.get(CONF_BATTERY_EFFICIENCY, 95.0)
        self.battery_min_soc = entry.data.get(CONF_BATTERY_MIN_SOC, 10.0)
        self.battery_max_soc = entry.data.get(CONF_BATTERY_MAX_SOC, 90.0)
        self.battery_soc_sensor = entry.data.get(CONF_BATTERY_SOC_SENSOR)
        self.battery_power_sensor = entry.data.get(CONF_BATTERY_CHARGE_POWER_SENSOR)  # Signed sensor

        self.deferrable_load_sensors: list[str] = entry.data.get(CONF_DEFERRABLE_LOAD_SENSORS, [])
        self.deferrable_load_max_kw: list[float] = entry.data.get(CONF_DEFERRABLE_LOAD_MAX_KW, [])
        self.deferrable_load_switches: list[str] = entry.data.get(CONF_DEFERRABLE_LOAD_SWITCHES, [])
        # SOC ceiling config, carried through _get_deferrable_data so advisory/coordinator.py
        # can add a LIVE reading on top (see CONF_DEFERRABLE_LOAD_SOC_MAX_PERCENT). Static
        # config only here — this class's own LP use (plan-comparison backtest) never sets
        # soc_initial_percent, so the LP's SOC-tracking path never activates for it.
        self.deferrable_load_soc_sensors: list[str] = entry.data.get(CONF_DEFERRABLE_LOAD_SOC_SENSORS, [])
        self.deferrable_load_soc_max_percent: list[float] = entry.data.get(
            CONF_DEFERRABLE_LOAD_SOC_MAX_PERCENT, []
        )
        self.deferrable_load_soc_capacity_kwh: list[float] = entry.data.get(
            CONF_DEFERRABLE_LOAD_SOC_CAPACITY_KWH, []
        )
        # Modulating-load wiring, read only to derive each device's min_kw floor (below).
        # Absent from every config entry saved before that feature, hence the `or []`.
        self.deferrable_load_setpoint: list[str] = entry.data.get(
            CONF_DEFERRABLE_LOAD_SETPOINT, []) or []
        self.deferrable_load_min_current: list = entry.data.get(
            CONF_DEFERRABLE_LOAD_MIN_CURRENT, []) or []
        self.deferrable_load_phases: list = entry.data.get(CONF_DEFERRABLE_LOAD_PHASES, []) or []
        self.deferrable_load_voltage: list = entry.data.get(CONF_DEFERRABLE_LOAD_VOLTAGE, []) or []
        # Controlled Load register wiring, parallel to deferrable_load_sensors ("" = not
        # CL-wired) — see _build_cl_devices for how this turns into a flat bill line.
        self.deferrable_load_controlled_load: list[str] = entry.data.get(
            CONF_DEFERRABLE_LOAD_CONTROLLED_LOAD, [])
        self.deferrable_load_cl_in_aggregate: list[bool] = entry.data.get(
            CONF_DEFERRABLE_LOAD_CL_IN_AGGREGATE, [])
        # Declared loads with no HA sensor at all (the normal case for a genuine
        # Controlled Load circuit — see const.py's docstring on the CONF_*_DUMMY_*
        # keys). Parsed once here; _build_cl_devices merges the CL-wired ones in
        # with the sensor-backed devices above.
        self.declared_loads: list[dict] = self._parse_declared_loads(entry)
        self.current_plan_override: str | None = entry.data.get("current_plan")
        # Full plan-switch history log ({date, plan_name} entries), set by the
        # PlanDataView/PlanStreamView handlers in __init__.py for a custom date-range
        # calculation. When a switch falls inside [start_date, end_date), this drives
        # the multi-segment actual-cost split in calculate_plan_costs instead of the
        # single current_plan_override above — see _plan_history_segments.
        self.plan_history_entries: list[dict] | None = None

        # Household's own network (DNSP) tariff code(s), parsed once. None = not
        # configured = never filter (see calculate_plan_costs).
        self.network_tariff_codes: set[str] | None = parse_network_tariff_codes(
            entry.data.get(CONF_NETWORK_TARIFF_CODES)
        )

        # Household's own postcode. Blank/unset = not configured = never filter
        # (see calculate_plan_costs) — same "don't know, don't filter" contract
        # as network_tariff_codes above.
        self.postcode: str | None = (entry.data.get(CONF_POSTCODE) or "").strip() or None

        # Initialize battery optimizer if battery is configured
        self.battery_optimizer = None
        if self.has_battery:
            self.battery_optimizer = BatteryOptimizer(
                capacity_kwh=self.battery_capacity,
                max_charge_rate_kw=self.battery_max_charge_rate,
                max_discharge_rate_kw=self.battery_max_discharge_rate,
                efficiency_percent=self.battery_efficiency,
                min_soc_percent=self.battery_min_soc,
                max_soc_percent=self.battery_max_soc,
            )
            _LOGGER.info(f"Battery optimizer initialized: {self.battery_capacity}kWh battery")

    def _get_min_export_price(self) -> float:
        """Live value from the dashboard number entity (see number.py), not a
        cached config-flow snapshot — read fresh on every LP call so a change
        the user makes takes effect on the next comparison, no reload needed.
        Stored as c/kWh; converted here to $/kWh to match the optimizer's rate
        units."""
        from .runtime_settings import get_live_number
        cents = get_live_number(
            self.hass, self.entry.entry_id, "min_export_price",
            self.entry.data.get(CONF_MIN_EXPORT_PRICE, 0.0),
        )
        return cents / 100.0

    def _duplicate_plan_keys(self) -> set[str]:
        """Display keys claimed by more than one plan in the current catalogue.

        `plan_costs` and `plan_details` are dicts keyed on "{retailer} - {name}",
        so two plans sharing one display name meant the second silently
        overwrote the first and vanished from the comparison entirely. That is
        not hypothetical: on 2026-08-28 sixteen pairs collided at once (AGL's
        Single Rate and Time of Use "Residential Netflix Plan", Origin Basic,
        Real Deal, Everyday Easy...), because retailers submit one display name
        per tariff type and PRD authoring carried the name through verbatim.

        The names themselves were then disambiguated in the plan data, so in
        practice this returns an empty set. It stays as the structural guard:
        the data can regress with the next authored plan, and a comparison
        product silently dropping a plan is worse than an ugly label.
        """
        seen: dict[str, int] = {}
        for plan in self._get_plans():
            key = f"{plan.retailer} - {plan.plan_name}"
            seen[key] = seen.get(key, 0) + 1
        return {k for k, n in seen.items() if n > 1}

    def _plan_key(self, plan, duplicates: set[str]) -> str:
        """Unique display key for one plan. Must be computed identically
        everywhere — `_detect_current_plan` and the pricing loop derive the
        user's own plan key separately, and a suffix applied in only one of them
        would stop the current plan being recognised as current."""
        key = f"{plan.retailer} - {plan.plan_name}"
        if key not in duplicates:
            return key
        # Deterministic and order-independent: keyed on the slug, not on which
        # plan the iteration happened to reach first.
        return f"{key} [{getattr(plan, 'plan_id', '') or 'variant'}]"

    @staticmethod
    def _plan_required_codes(plan) -> set[str]:
        """Parse `plan.required_network_tariff_codes` (comma-string or None) into a
        normalized set. Empty set means "no requirement" — never filters."""
        raw = getattr(plan, "required_network_tariff_codes", None)
        if not raw:
            return set()
        return {c.strip().upper() for c in raw.split(",") if c.strip()}

    @staticmethod
    def _plan_included_postcodes(plan) -> set[int]:
        """Parse `plan.included_postcodes` (comma-string of postcodes and/or
        inclusive ranges like "2000-2999", or None) into a normalized set of
        ints. Empty set means "no restriction" — never filters. Malformed
        entries are skipped rather than raising, so one bad hand-typed range
        in the editor can't take the whole plan out of every comparison."""
        raw = getattr(plan, "included_postcodes", None)
        if not raw:
            return set()
        postcodes: set[int] = set()
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                if "-" in part:
                    start_s, end_s = part.split("-", 1)
                    start, end = int(start_s), int(end_s)
                    postcodes.update(range(min(start, end), max(start, end) + 1))
                else:
                    postcodes.add(int(part))
            except ValueError:
                continue
        return postcodes

    def _get_plans(self) -> list[RetailerPlan]:
        """Return plan objects from API data. Tier filtering is enforced by the API.

        When version history for the analysis period has been loaded
        (see _fetch_plan_history), plans that changed during the period come
        back as VersionedPlan wrappers; otherwise current-version plans.
        """
        if not self.plan_data:
            _LOGGER.warning("No plan data loaded from API; calculation will have no plans.")
            return []
        if self.plan_history and self._history_period:
            return versioned_plans_from_history(
                self.plan_data, self.plan_history, self.network_operators,
                self._history_period[0], self._history_period[1])
        return plans_from_api_data(self.plan_data, self.network_operators)

    def _parse_declared_loads(self, entry: ConfigEntry) -> list[dict]:
        """Parse the fixed-slot declared/unmonitored-load config into a list of
        dicts, skipping any slot with a blank name (the "unused slot" convention —
        see const.py's CONF_DEFERRABLE_LOAD_DUMMY_* docstring)."""
        names = entry.data.get(CONF_DEFERRABLE_LOAD_DUMMY_NAMES, [])
        kwh = entry.data.get(CONF_DEFERRABLE_LOAD_DUMMY_KWH, [])
        cl = entry.data.get(CONF_DEFERRABLE_LOAD_DUMMY_CONTROLLED_LOAD, [])
        in_agg = entry.data.get(CONF_DEFERRABLE_LOAD_DUMMY_CL_IN_AGGREGATE, [])
        loads = []
        for i, name in enumerate(names):
            if not name:
                continue
            loads.append({
                'name': name,
                'daily_kwh': float(kwh[i]) if i < len(kwh) else 0.0,
                'controlled_load': cl[i] if i < len(cl) else "",
                'in_aggregate': bool(in_agg[i]) if i < len(in_agg) else False,
            })
        return loads

    def _deferrable_visibility(self) -> list[bool]:
        """Per-device "Show In Power Flow" switch state (switch.py's
        GridLensDeferrableVisibleSwitch), indexed exactly like self.deferrable_load_sensors —
        same {entry_id}_deferrable_visible_{sensor_id} unique_id scheme sensor.py's
        _build_deferrable_loads() resolves (keyed by the device's own sensor_id, not its
        list index — see __init__.py's _migrate_deferrable_positional_unique_ids), same
        fail-open semantics as that method's visible_entity field and
        grid-lens-powerflow-card.js's _isLoadVisible() (a missing entity, e.g. mid-setup,
        reads as visible rather than hiding everything).

        True = show this device in the Power chart / Plan Comparison breakdown, False = the
        user's hide button is off. Purely a display filter — see calculate_plan_costs' use
        of it: daily_kwh still feeds the LP for every alternative plan unchanged, exactly
        like the Power Flow node-hide button never touches Load Control/schedule/greedy
        logic/the LP optimizer. A hidden load still needs to run; only its own line/bar
        disappears from the charts.
        """
        ent_reg = async_get_entity_registry(self.hass)
        out = []
        for sensor_id in self.deferrable_load_sensors:
            visible_entity = ent_reg.async_get_entity_id(
                "switch", DOMAIN, f"{self.entry.entry_id}_deferrable_visible_{sensor_id}"
            )
            st = self.hass.states.get(visible_entity) if visible_entity else None
            out.append(not (st and st.state == "off"))
        return out

    def _build_cl_devices(self, deferrable_loads: list[dict]) -> list[dict]:
        """Combine sensor-backed and declared devices that are wired to a Controlled
        Load register into one list, each with the total daily kWh _compute_bill_items
        needs to price them (uniform whether the figure came from real sensor history
        or a user estimate — the LP already treats both the same way; see
        CONF_DEFERRABLE_LOAD_CONTROLLED_LOAD's docstring for why no LP timing variable
        is needed for CL pricing correctness).

        Returns [{'name', 'register', 'daily_kwh', 'in_aggregate'}, ...].
        """
        by_sensor = {d['sensor_id']: d['daily_kwh'] for d in deferrable_loads}
        devices = []
        for i, sensor_id in enumerate(self.deferrable_load_sensors):
            register = (
                self.deferrable_load_controlled_load[i]
                if i < len(self.deferrable_load_controlled_load) else ""
            )
            if not register:
                continue
            devices.append({
                'name': resolve_device_name(self.hass, None, sensor_id) or sensor_id,
                'register': register,
                'daily_kwh': by_sensor.get(sensor_id, 0.0),
                'in_aggregate': (
                    bool(self.deferrable_load_cl_in_aggregate[i])
                    if i < len(self.deferrable_load_cl_in_aggregate) else False
                ),
            })
        for d in self.declared_loads:
            if not d['controlled_load']:
                continue
            devices.append({
                'name': d['name'],
                'register': d['controlled_load'],
                'daily_kwh': d['daily_kwh'],
                'in_aggregate': d['in_aggregate'],
            })
        return devices

    async def _fetch_plan_history(self, start_date: datetime, end_date: datetime) -> None:
        """Fetch /plans/history for the analysis period. Best-effort: any
        failure leaves plan_history unset and calculation proceeds on current
        rates (the pre-versioning behaviour)."""
        from homeassistant.helpers.aiohttp_client import async_get_clientsession
        import aiohttp as _aiohttp
        from .const import (
            CONF_GRIDLENS_API_KEY, CONF_GRIDLENS_API_URL, CONF_STATE,
            CONF_DISTRIBUTOR,
        )
        self.plan_history = None
        self._history_period = None
        api_key = self.entry.data.get(CONF_GRIDLENS_API_KEY, "")
        api_url = self.entry.data.get(CONF_GRIDLENS_API_URL, "https://api.gridlens.au")
        if not api_key:
            return
        params = {
            "state": self.entry.data.get(CONF_STATE, "NSW"),
            "from": start_date.date().isoformat(),
            "to": end_date.date().isoformat(),
        }
        network = self.entry.data.get(CONF_DISTRIBUTOR, "")
        if network:
            params["network"] = network
        try:
            session = async_get_clientsession(self.hass)
            async with session.get(
                f"{api_url}/plans/history", params=params,
                headers={"X-API-Key": api_key,
                         "User-Agent": "GridLens-HA-Integration/1.0"},
                timeout=_aiohttp.ClientTimeout(total=20),
            ) as resp:
                if resp.status != 200:
                    _LOGGER.warning("plans/history returned %s; using current rates",
                                    resp.status)
                    return
                payload = await resp.json()
        except Exception as exc:
            _LOGGER.warning("plans/history fetch failed (%s); using current rates", exc)
            return
        history = payload.get("plans") or {}
        self.plan_history = history
        self._history_period = (start_date, end_date)
        n_versioned = sum(1 for v in history.values() if len(v) > 1)
        if n_versioned:
            _LOGGER.info("Plan history loaded: %d plan(s) changed during the "
                         "analysis period; old intervals will use the rates in "
                         "force at the time", n_versioned)

    async def calculate_plan_costs(
        self,
        start_date: datetime = None,
        end_date: datetime = None,
        on_plan_ready=None,  # async callable(plan_key, detail, meta) — called after each plan
        on_progress=None,    # async callable(message, step, total) — called after each data fetch
        on_period_progress=None,  # async callable(message, step, total) — see _rank_plans_for_period
        exclude_greedy: bool = False,
        skip_period_alternatives: bool = False,  # see `periods` construction below
        whatif_battery_kwh: float | None = None,
        whatif_solar_pct: float | None = None,
    ) -> dict[str, Any]:
        """Calculate costs for all plans based on historical usage.

        With battery:
        - Current plan: Uses ACTUAL battery behavior from sensors
        - Alternative plans: Uses OPTIMIZED battery strategy

        Args:
            start_date: Start of analysis period (defaults to 30 days ago)
            end_date: End of analysis period (defaults to now)
            exclude_greedy: When True, each deferrable device's daily_kwh target (fed to
                the LP for scoring ALTERNATIVE plans only — never the current plan's actual
                bill, computed separately above) has its tracked Greedy Consumption energy
                (greedy_energy.py) subtracted first. See _get_deferrable_data.
            skip_period_alternatives: When True, a multi-period `periods` result still gets
                each period's correct actual-usage bill (cheap — no LP), but skips ranking
                every candidate plan against each period (an extra LP solve per plan per
                period, on top of the whole-window loop — real time for a large plan
                catalogue). Set by GridLensCoordinator's unattended background refresh,
                which repeats on its own schedule forever and has no interactive card
                watching it pay that cost; PlanDataView/PlanStreamView (someone actually
                looking at the Plan Comparison card) leave this False.
            whatif_battery_kwh: "What if?" hypothetical battery size in kWh, or None to
                use the household's real configured battery (or none, if unconfigured)
                unchanged. 0 simulates having no battery at all, even on an install that
                really has one. See the "What-if analysis" note above `_get_plans` — this
                is the ONE deliberate, clearly-labelled exception to "the plan the user is
                actually on is never run through the LP": a hypothetical battery/solar size
                has no real meter data to price from, so even the held plan must go through
                the same LP path as every alternative when either override is set.
            whatif_solar_pct: "What if?" hypothetical solar production, as a percentage of
                the household's real measured solar (0 = no solar, 100 = unchanged, 200 =
                double), or None to leave solar unchanged. A simple production-scaling
                approximation (ignores inverter clipping / orientation changes for a
                differently-shaped array) rather than a true panel-physics model — adequate
                for a comparison estimate, not a substitute for an installer quote.
        """
        whatif_active = whatif_battery_kwh is not None or whatif_solar_pct is not None
        # Default to last 30 days if not specified (UTC-aware)
        if end_date is None:
            end_date = datetime.now(timezone.utc)
        if start_date is None:
            start_date = end_date - timedelta(days=30)
        
        # Calculate actual days in period. Use round() so that a period ending at
        # 23:59:59 (total_seconds just under N×86400) still counts as N days.
        actual_days = round((end_date - start_date).total_seconds() / 86400)

        # Load plan version history so past intervals are priced with the plan
        # version in force at the time (falls back to current rates on failure).
        await self._fetch_plan_history(start_date, end_date)

        # Build the fetch-phase step count up front so the SSE stream can report
        # real progress instead of one opaque "Fetching…" message for the whole
        # phase. Each condition below mirrors an `if <sensor>:` fetch further down.
        _fetch_total = 1  # usage_data is always fetched
        if self.solar_sensor:
            _fetch_total += 1
        if self.grid_export_sensor:
            _fetch_total += 1
        if self.battery_power_sensor:
            _fetch_total += 1
        if self.deferrable_load_sensors:
            _fetch_total += 1
        if self.battery_soc_sensor:
            _fetch_total += 1
        if any(getattr(p, 'aemo_price_sensor', None) for p in self._get_plans()):
            _fetch_total += 1
        if any(getattr(p, 'has_spot_pricing', False) for p in self._get_plans()):
            _fetch_total += 1
        if self.import_price_sensor:
            _fetch_total += 1
        if self.export_price_sensor:
            _fetch_total += 1
        _fetch_done = 0

        async def _progress(message: str) -> None:
            nonlocal _fetch_done
            _fetch_done += 1
            if on_progress:
                await on_progress(message, _fetch_done, _fetch_total)

        usage_data = await self._get_usage_data(start_date, end_date)
        await _progress("Fetched grid import / load history")

        if not usage_data:
            _LOGGER.info("No usage data available yet")
            return {
                "current_plan_energy_cost": 0,
                "current_plan_monthly_fee": 25.00,
                "current_plan_total": 25.00,
                "alternative_plans": {},
                "usage_days": 0,
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
                "calculation_date": datetime.now().isoformat(),
                "status": "waiting_for_data",
                "message": "Waiting for energy usage data. Check back in 24 hours.",
            }

        # Get solar data (used for battery optimisation modelling, not for deriving import/export)
        solar_data = []
        if self.solar_sensor:
            solar_data = await self._get_usage_data(start_date, end_date, self.solar_sensor)
            await _progress("Fetched solar production history")

        # Determine grid import and export.
        # When dedicated import/export sensors are configured, use them directly —
        # energy_sensor IS already the net grid import, so never subtract solar from it.
        # Only fall back to load-minus-solar if there is no export sensor (i.e. the
        # energy_sensor is a total-load sensor, not a grid-import sensor).
        grid_export_data = []
        export_fine_data = []
        if self.grid_export_sensor:
            grid_export_data = await self._get_usage_data(start_date, end_date, self.grid_export_sensor)
            _LOGGER.warning(
                f"Using direct sensors — import: {sum(d['value'] for d in usage_data):.2f} kWh, "
                f"export: {sum(d['value'] for d in grid_export_data):.2f} kWh"
            )
            # 5-minute export series for FiT-window attribution in bill items.
            # Hourly buckets cannot resolve sub-hourly FiT windows (e.g. Flow Power's
            # 17:30-19:30: the 17:00 bucket's start timestamp falls outside the window,
            # but most of its export can be inside it). Short-term statistics may only
            # cover part of the period — _compute_bill_items falls back to pro-rated
            # hourly buckets for uncovered hours.
            export_fine_data = await self._get_usage_data(
                start_date, end_date, self.grid_export_sensor, period="5minute"
            )
            await _progress("Fetched grid export history")
        elif self.solar_sensor and solar_data:
            # No dedicated export sensor: derive import/export from (total load) − solar
            usage_data, grid_export_data = self._calculate_grid_import(usage_data, solar_data)
            _LOGGER.warning(
                f"Derived from load−solar — import: {sum(d['value'] for d in usage_data):.2f} kWh, "
                f"export: {sum(d['value'] for d in grid_export_data):.2f} kWh"
            )

        # GridLens's own durable archive of per-day rate-window kWh splits
        # (subhourly_archive.py) — covers the current-plan import/export window
        # attribution above for days whose 5-minute recorder data has since been
        # purged, so a bill checked long after the billing period still gets
        # window-accurate kWh instead of the even pro-rated approximation.
        subhourly_archive = await self._get_subhourly_archive_days(start_date, end_date)

        # Fetch actual battery charge/discharge history once — this is the most
        # expensive query in the whole calculation (raw state_changes over the
        # full period for a high-frequency power sensor, then integrated in
        # Python), so it must not be fetched more than once per calculation.
        # Used for:
        #   1. Feeding the current-plan cost calculation (actual behavior)
        #   2. Computing true house load for LP (strips grid-to-battery charging)
        #   3. Populating battery chart columns on market-linked plan profiles
        battery_data: list[dict] = []
        battery_hod_avg: dict = {}
        if self.battery_power_sensor:
            battery_data = await self._get_battery_behavior(start_date, end_date)
            if battery_data:
                battery_hod_avg = self._aggregate_battery_by_hod(battery_data)
            await _progress("Fetched battery charge/discharge history")

        # Calculate current plan's actual cost with ACTUAL battery behavior
        current_plan_energy_cost = await self._calculate_current_plan_cost_with_battery(
            usage_data,
            grid_export_data,
            solar_data,
            start_date,
            end_date,
            battery_data=battery_data,
        )

        # True house load = solar + grid_import - grid_export + discharge - charge.
        # When EMHASS/HEMS grid-charges the battery, that shows up as grid import
        # but is NOT household demand.  Leaving it in would force the LP for
        # alternative plans to satisfy that artificial load, producing nonsense.
        true_load_data = self._compute_true_load_data(
            solar_data, usage_data, grid_export_data, battery_data
        )

        # Deferrable loads: fetch per-device data, build LP load list, and combined time series.
        # Each device gets its own LP variable with its own max kW and daily kWh target —
        # this is critical because e.g. a 1.8 kW EV charger needs many more hours than a
        # 4.7 kW hot water system to deliver the same energy; combining them loses this.
        deferrable_data: list[dict] = []
        deferrable_hod_avg: dict = {}
        deferrable_loads: list[dict] = []
        deferrable_per_sensor_hod: list[dict] = []
        if self.deferrable_load_sensors:
            deferrable_data, deferrable_loads, deferrable_per_sensor_hod = await self._get_deferrable_data(
                start_date, end_date, exclude_greedy=exclude_greedy
            )
            await _progress("Fetched deferrable load history")
            if deferrable_data:
                deferrable_hod_avg = self._aggregate_kwh_by_hod(deferrable_data)
                for load in deferrable_loads:
                    _LOGGER.warning(
                        "Deferrable load %s: %.2f kWh/day, max %.1f kW (min %.1f h/day to complete)",
                        load['sensor_id'], load['daily_kwh'], load['max_kw'],
                        load['daily_kwh'] / load['max_kw'] if load['max_kw'] > 0 else 0,
                    )

        # Devices the user has hidden via each one's "Show In Power Flow" switch — see
        # _deferrable_visibility(). Purely a display filter applied below to the
        # deferrable_devices/deferrable_per_device fields the frontend charts read;
        # deferrable_loads/deferrable_per_sensor_hod themselves are left untouched so the
        # LP, CL pricing, and every dollar figure keep accounting for a hidden device's
        # real energy exactly as before.
        visible_flags = (
            self._deferrable_visibility() if self.deferrable_load_sensors else []
        )
        visible_sensor_ids = {
            sid for sid, vis in zip(self.deferrable_load_sensors, visible_flags) if vis
        }
        visible_hod_positions = [i for i, vis in enumerate(visible_flags) if vis]

        # Controlled-Load-wired devices (sensor-backed or declared) — priced separately
        # in _compute_bill_items, not part of the LP's normal deferrable dispatch (the
        # LP's own timing choice doesn't affect a CL rate's dollar value, since it has
        # no time-of-day structure; see _build_cl_devices).
        cl_devices = self._build_cl_devices(deferrable_loads)
        if cl_devices:
            _LOGGER.warning(
                "Controlled Load devices: %s",
                ", ".join(f"{d['name']} ({d['register']}, {d['daily_kwh']:.2f} kWh/day)" for d in cl_devices),
            )

        # Base load = true household demand minus deferrable loads.
        # The LP will re-optimise when to deliver the same total kWh per day.
        base_load_data = self._subtract_ev_from_load(true_load_data, deferrable_data)

        # ── What-if solar scaling ────────────────────────────────────────────────
        # Must happen AFTER true_load_data/base_load_data above, which need the
        # REAL solar to correctly back out real household demand from real grid
        # import/export. Every use of `solar_data` from here down — the hour-of-day
        # chart average, the energy-flow payload, and every plan's LP/simple pricing
        # call — sees the hypothetical (scaled) series instead, a single point of
        # substitution rather than threading two parallel solar series through the
        # rest of the function.
        if whatif_active and whatif_solar_pct is not None and solar_data:
            _solar_scale = max(0.0, whatif_solar_pct) / 100.0
            solar_data = [
                {**d, 'value': d['value'] * _solar_scale} for d in solar_data
            ]

        # SOC by hour-of-day for chart display (uses HA statistics mean, fast).
        soc_hod_avg: dict = {}
        if self.battery_soc_sensor:
            soc_hod_avg = await self._get_avg_stat_by_hod(
                self.battery_soc_sensor, start_date, end_date, stat="mean"
            )
            await _progress("Fetched battery SOC history")

        # Average home load and solar by hour-of-day for chart display.
        home_load_hod_avg = self._aggregate_kwh_by_hod(base_load_data)
        solar_hod_avg = self._aggregate_kwh_by_hod(solar_data) if solar_data else {}
        total_deferrable_daily_kwh = sum(d['daily_kwh'] for d in deferrable_loads)
        _LOGGER.warning(
            "Profile data ready: %d hod SOC entries, %.1f kWh/day base load avg, %.2f kWh/day deferrable (%d devices)",
            len(soc_hod_avg),
            sum(home_load_hod_avg.values()),
            total_deferrable_daily_kwh,
            len(deferrable_loads),
        )

        # One scan of the catalogue, reused by every key derivation below so the
        # pricing loop and _detect_current_plan cannot disagree about a key.
        _dup_keys = self._duplicate_plan_keys()
        if _dup_keys:
            _LOGGER.warning(
                "%d plan display name(s) are shared by more than one plan and are "
                "being suffixed with the plan id to keep them distinct: %s",
                len(_dup_keys), ", ".join(sorted(_dup_keys)))

        # If a plan-switch history log was supplied for this calculation (custom
        # date-range views — see PlanDataView/PlanStreamView), work out whether the
        # window actually spans a switch. len<=1 means "no switch in this window":
        # current_plan_override is set to that one plan (identical to the old
        # single-lookup behaviour) and current_plan_segments stays None so the
        # per-plan loop below takes its normal single-plan path unchanged. A real
        # multi-plan split anchors current_plan_override to the LAST segment (the
        # plan actually held as of end_date, i.e. "now") purely so current_plan_name
        # below — and therefore the label shown to the user — is the plan they're
        # actually on, while current_plan_segments drives the real per-day-correct
        # dollar total in the loop.
        current_plan_segments: list[tuple[str, datetime, datetime]] | None = None
        if self.plan_history_entries:
            _segs = self._plan_history_segments(self.plan_history_entries, start_date, end_date)
            if len(_segs) > 1:
                current_plan_segments = _segs
                self.current_plan_override = _segs[-1][0]
                _LOGGER.info(
                    "Plan history spans %d plan(s) within this window: %s",
                    len(_segs), " -> ".join(f"{name} from {s.date()}" for name, s, _e in _segs))
            elif len(_segs) == 1:
                self.current_plan_override = _segs[0][0]

        # Identify the current plan (the one the user is actually on).
        # Only this plan uses real sensor data; all other plans are LP-optimised.
        _, current_plan_name = self._detect_current_plan(actual_days)
        _LOGGER.warning("Current plan detected: %s", current_plan_name or "(none)")

        # PEA calculation for Flow Power (and any future plan with aemo_price_sensor).
        # Fetch AEMO dispatch prices once; compute PEA from actual grid import vs market prices.
        pea_results: dict = {}  # plan_key → pea_result dict
        _aemo_price_cache: dict[str, list[dict]] = {}  # aemo_sensor → price series
        _pea_plans_with_sensor = [
            p for p in self._get_plans() if getattr(p, 'aemo_price_sensor', None)
        ]
        for _pea_plan in _pea_plans_with_sensor:
            aemo_sensor = _pea_plan.aemo_price_sensor
            bpea = getattr(_pea_plan, 'bpea', 0.017)
            _pea_key = self._plan_key(_pea_plan, _dup_keys)
            # Multiple plans (e.g. several Flow Power variants) share the same
            # household AEMO sensor — fetch its raw 5-min history only once.
            if aemo_sensor not in _aemo_price_cache:
                _aemo_price_cache[aemo_sensor] = await self._fetch_5min_prices(
                    aemo_sensor, start_date, end_date
                )
            price_series = _aemo_price_cache[aemo_sensor]
            if price_series:
                result = self._compute_pea_credit(usage_data, price_series, bpea)
                if result:
                    pea_results[_pea_key] = result
                    _LOGGER.warning(
                        "PEA for %s: credit=$%.2f (LWAP=%.2fc TWAP=%.2fc PEA=%.3fc/kWh)",
                        _pea_key, result['pea_credit'],
                        result['lwap_c'], result['twap_c'], result['pea_c'],
                    )
            else:
                _LOGGER.warning(
                    "No AEMO price data for PEA calculation (%s); check %s has statistics",
                    _pea_key, aemo_sensor,
                )
        if _pea_plans_with_sensor:
            await _progress("Fetched AEMO spot price history")

        # Spot pricing (market-linked plans, e.g. Amber Smart Shift): fetch the
        # AEMO regional reference price (RRP) once and build a per-plan retail
        # rate series from each plan's wholesale->retail transform. Without this,
        # market-linked ALTERNATIVES are priced from static "(estimate)" bands
        # that carry no spot volatility and a fictional flat export rate — which
        # is why Amber's Solar Sharer standing offer was out-ranking Smart Shift.
        # See gridlens-api/docs/SPOT_PRICING_DESIGN.md.
        # spot_retail: plan_key -> (import_by_hour, export_by_hour), each
        # {hour_utc (datetime) -> $/kWh}. Absent hours fall back to plan rates.
        spot_retail: dict = {}
        _spot_plans = [p for p in self._get_plans() if getattr(p, 'has_spot_pricing', False)]
        if _spot_plans:
            _rrp_cache: dict[str, list[dict]] = {}
            for _sp_plan in _spot_plans:
                _sp_key = self._plan_key(_sp_plan, _dup_keys)
                aemo_sensor = self._resolve_aemo_rrp_sensor(_sp_plan)
                if not aemo_sensor:
                    _LOGGER.warning(
                        "Spot plan %s: no AEMO RRP sensor found (install has no "
                        "aemo_nem 5-min price sensor?) — falling back to estimate bands",
                        _sp_key)
                    continue
                if aemo_sensor not in _rrp_cache:
                    _rrp_cache[aemo_sensor] = await self._fetch_5min_prices(
                        aemo_sensor, start_date, end_date)
                rrp = _rrp_cache[aemo_sensor]
                if not rrp:
                    _LOGGER.warning(
                        "Spot plan %s: %s has no history for the period — "
                        "falling back to estimate bands", _sp_key, aemo_sensor)
                    continue
                spot_retail[_sp_key] = self._spot_retail_rates(_sp_plan, rrp)
                _LOGGER.warning(
                    "Spot pricing for %s from %s: %d hourly retail slots "
                    "(import avg %.1fc, export avg %.1fc)",
                    _sp_key, aemo_sensor, len(spot_retail[_sp_key][0]),
                    100 * (sum(spot_retail[_sp_key][0].values()) / max(1, len(spot_retail[_sp_key][0]))),
                    100 * (sum(spot_retail[_sp_key][1].values()) / max(1, len(spot_retail[_sp_key][1]))),
                )
            await _progress("Fetched AEMO spot price history")

        # Pre-fetch everything needed for per-plan hourly profiles and bill items
        # so these can be computed inside the plan loop (enabling streaming callbacks).
        avg_import_prices = {}
        avg_export_prices = {}
        if self.import_price_sensor:
            avg_import_prices = await self._get_avg_price_by_hour(
                self.import_price_sensor, start_date, end_date
            )
            await _progress("Fetched import price history")
        if self.export_price_sensor:
            avg_export_prices = await self._get_avg_price_by_hour(
                self.export_price_sensor, start_date, end_date
            )
            await _progress("Fetched export price history")
        hourly_day_profile = self._compute_hourly_day_profile(usage_data, grid_export_data)
        energy_flows = await self._prepare_energy_flow_data(
            usage_data,
            solar_data if solar_data else [],
            grid_export_data,
            start_date,
            end_date,
            precomputed_battery_data=battery_data,
        )

        # Calculate costs for all plans.
        # Sort so the current plan runs first — it skips the LP and returns immediately,
        # allowing the streaming callback to render it before alternatives finish.
        plan_costs = {}
        plan_optimization_results = {}
        current_plan_total = None

        _LOGGER.warning(f"Battery check: has_battery={self.has_battery}, optimizer={bool(self.battery_optimizer)}, solar_data={len(solar_data) if solar_data else 0} records")

        # Network-tariff-code filter: drop plans gated to a DNSP tariff the household
        # hasn't confirmed they're on. Only applies when BOTH sides are known — a plan
        # with no requirement, or a household with no code configured, is never
        # filtered. The household's actually-held plan is always kept regardless (it
        # must always be priceable, tariff mismatch or not — _detect_current_plan
        # already identified it from unfiltered _get_plans()).
        _candidate_plans = self._get_plans()

        # Data-availability filter (bill-sourced runs). Unlike the eligibility
        # filters below, this one keeps its reasons: a plan dropped because we
        # cannot price it honestly has to be *shown* as excluded and why, or the
        # user reads its absence as "not available to me". Note the current plan
        # is NOT exempted here, because the exemption below exists to guarantee
        # the held plan is priceable — and if it isn't priceable, pricing it
        # anyway is the failure, not the refusal.
        self.excluded_plans = {}
        if self.plan_filter is not None:
            _kept = []
            for _p in _candidate_plans:
                _why = self.plan_filter(_p)
                if _why:
                    self.excluded_plans[self._plan_key(_p, _dup_keys)] = {
                        'plan_id': getattr(_p, 'plan_id', ''),
                        'retailer': getattr(_p, 'retailer', ''),
                        'plan_name': getattr(_p, 'plan_name', ''),
                        'reason': _why,
                    }
                else:
                    _kept.append(_p)
            if self.excluded_plans:
                _LOGGER.warning(
                    "Usage source cannot price %d of %d plan(s); reasons: %s",
                    len(self.excluded_plans), len(_candidate_plans),
                    ", ".join(sorted({v['reason'].split(':')[0]
                                      for v in self.excluded_plans.values()})),
                )
            _candidate_plans = _kept

        if self.network_tariff_codes:
            _candidate_plans = [
                p for p in _candidate_plans
                if self._plan_key(p, _dup_keys) == current_plan_name
                or not self._plan_required_codes(p)
                or self._plan_required_codes(p) & self.network_tariff_codes
            ]

        # Postcode filter: drop plans not offered at the household's own postcode.
        # Same "both sides known, current plan always kept" contract as the
        # tariff-code filter above.
        if self.postcode:
            try:
                _household_postcode = int(self.postcode)
            except ValueError:
                _household_postcode = None
            if _household_postcode is not None:
                _candidate_plans = [
                    p for p in _candidate_plans
                    if self._plan_key(p, _dup_keys) == current_plan_name
                    or not self._plan_included_postcodes(p)
                    or _household_postcode in self._plan_included_postcodes(p)
                ]

        all_plans_ordered = sorted(
            _candidate_plans,
            key=lambda p: 0 if self._plan_key(p, _dup_keys) == current_plan_name else 1,
        )

        # ── What-if battery override ─────────────────────────────────────────────
        # `_calculate_plan_cost_with_battery_optimization` reads `self.battery_optimizer`
        # directly rather than taking one as an argument, so a hypothetical battery size
        # is applied by temporarily swapping the instance's own battery config for the
        # scope of the pricing loop below, restored right after it (see `_orig_has_battery`
        # below). Safe because `_calc_lock()` (see __init__.py) guarantees no other
        # `calculate_plan_costs` call runs concurrently against this same PlanCalculator's
        # config entry, and every caller of this method builds a fresh `PlanCalculator` per
        # request anyway.
        _orig_has_battery = self.has_battery
        _orig_battery_optimizer = self.battery_optimizer

        def _no_op_battery_optimizer() -> "BatteryOptimizer":
            # Route a hypothetical "no battery" through the SAME per-hour LP
            # solar/load/grid balance a real battery uses, instead of letting
            # the pricing loop below fall back to `_calculate_plan_cost_simple`/
            # `_compute_bill_items`'s raw-historical-usage path — that fallback
            # prices off the real, unscaled usage/export sensors and silently
            # ignores `whatif_solar_pct` entirely (see 2026-09-30 GRIDLENS_CHECKLIST
            # entry). Capacity is a tiny nonzero value, not 0 — battery_optimizer.py
            # divides by capacity_kwh when reporting soc_percent, and an exact 0
            # raises ZeroDivisionError. Zero charge/discharge rate bounds pin the
            # LP's battery variables at 0 every hour, so it can never actually
            # store energy — capacity is otherwise inert.
            return BatteryOptimizer(
                capacity_kwh=0.01,
                max_charge_rate_kw=0.0,
                max_discharge_rate_kw=0.0,
                efficiency_percent=95.0,
                min_soc_percent=10.0,
                max_soc_percent=90.0,
            )

        if whatif_active and whatif_battery_kwh is not None:
            if whatif_battery_kwh <= 0:
                self.has_battery = True
                self.battery_optimizer = _no_op_battery_optimizer()
            else:
                if _orig_has_battery and self.battery_capacity > 0:
                    # Scale rate limits with capacity so a "bigger battery" isn't
                    # modelled as the same charge/discharge power as the real one.
                    _rate_ratio = whatif_battery_kwh / self.battery_capacity
                    _max_charge = self.battery_max_charge_rate * _rate_ratio
                    _max_discharge = self.battery_max_discharge_rate * _rate_ratio
                    _efficiency = self.battery_efficiency
                    _min_soc = self.battery_min_soc
                    _max_soc = self.battery_max_soc
                else:
                    # No real battery configured to scale from — assume a
                    # conservative, common 0.5C charge/discharge rate.
                    _max_charge = whatif_battery_kwh * 0.5
                    _max_discharge = whatif_battery_kwh * 0.5
                    _efficiency = 95.0
                    _min_soc = 10.0
                    _max_soc = 90.0
                self.has_battery = True
                self.battery_optimizer = BatteryOptimizer(
                    capacity_kwh=whatif_battery_kwh,
                    max_charge_rate_kw=_max_charge,
                    max_discharge_rate_kw=_max_discharge,
                    efficiency_percent=_efficiency,
                    min_soc_percent=_min_soc,
                    max_soc_percent=_max_soc,
                )
                _LOGGER.info(
                    "What-if battery: %.1f kWh (%.2f/%.2f kW charge/discharge)",
                    whatif_battery_kwh, _max_charge, _max_discharge,
                )
        elif whatif_active and not _orig_has_battery:
            # Solar-only what-if (battery field left at its default) on a
            # household with no real battery: `whatif_battery_kwh` is None here,
            # so the branch above never runs, and without this the loop below
            # would price every plan off real historical usage/export — same
            # raw-fallback bug as the explicit "no battery" case, just reached
            # via the other path. A real battery's own optimizer is left
            # untouched (has a real, non-hypothetical dispatch to price from).
            self.has_battery = True
            self.battery_optimizer = _no_op_battery_optimizer()

        for plan in all_plans_ordered:
            plan_key = self._plan_key(plan, _dup_keys)
            is_current = (plan_key == current_plan_name)
            opt_result = None

            # ── Cost + optimisation ──────────────────────────────────────────────────
            # `and not whatif_active` — a what-if request has no real meter data for a
            # hypothetical battery/solar size, so the held plan is priced through the
            # exact same LP/simple path as every alternative in that case (see
            # `calculate_plan_costs`'s `whatif_battery_kwh`/`whatif_solar_pct` docstring).
            if is_current and not whatif_active:
                # The plan actually held isn't hypothetical — price it from what
                # really happened, never from the LP's optimal-dispatch fantasy
                # (opt_result stays None for the rest of this iteration; see the
                # "Bill items" section below, which is where the actual-usage
                # pricing against the plan's own tariff happens). Sensor-based
                # pricing is only correct here when the plan's own rate genuinely
                # is dynamic (is_market_linked, e.g. Amber SmartShift) — its static
                # import_rates JSON is a nominal reference, not the real historical
                # price, so tariff-pricing actual usage against it would be wrong.
                # Every other plan's published tariff *is* its real rate.
                if plan.is_market_linked:
                    _LOGGER.warning(f"Using ACTUAL sensor-priced calculation for current plan {plan_key}")
                    supply_amount = round(plan.daily_supply_charge * actual_days, 2)
                    cost = current_plan_energy_cost + supply_amount
                    plan_costs[plan_key] = cost
                    breakdown = {
                        'total': round(cost, 2),
                        'total_energy_cost': round(current_plan_energy_cost, 2),
                        'supply_charge': supply_amount,
                        'note': 'Priced from the configured price sensor (market-linked plan)',
                    }
                else:
                    _LOGGER.warning(f"Using ACTUAL tariff-priced calculation for current plan {plan_key}")
                    breakdown = {}
                plan_optimization_results[plan_key] = {
                    'optimization': None,
                    'breakdown': breakdown,
                    'strategy': plan.describe_strategy(),
                    'plan_info': plan.get_plan_info(),
                }
            elif self.has_battery and self.battery_optimizer and solar_data:
                _LOGGER.warning(f"Using OPTIMISED battery calculation for {plan_key}")
                cost, opt_result = await self._calculate_plan_cost_with_battery_optimization(
                    plan,
                    solar_data,
                    base_load_data,
                    grid_export_data,
                    deferrable_loads=deferrable_loads,
                    spot_series=spot_retail.get(plan_key),
                )
                fixed_credit = getattr(plan, 'fixed_daily_credit', 0.0) * actual_days
                plan_costs[plan_key] = cost - fixed_credit
                breakdown = plan.get_display_breakdown(opt_result)
                plan_optimization_results[plan_key] = {
                    'optimization': opt_result,
                    'breakdown': breakdown,
                    'strategy': plan.describe_strategy(),
                    'plan_info': plan.get_plan_info(),
                }
            else:
                _LOGGER.warning(f"Using SIMPLE calculation for {plan_key}")
                cost = self._calculate_plan_cost_simple(
                    usage_data, plan, spot_series=spot_retail.get(plan_key))
                fixed_credit = getattr(plan, 'fixed_daily_credit', 0.0) * actual_days
                plan_costs[plan_key] = cost - fixed_credit
                plan_optimization_results[plan_key] = {
                    'breakdown': {'total': cost, 'note': 'No battery optimisation available'},
                    'strategy': plan.describe_strategy(),
                    'plan_info': plan.get_plan_info(),
                }

            # ── Hourly profile ───────────────────────────────────────────────────────
            lp_day_profile = opt_result.get('day_profile') if opt_result else None
            # `whatif_active or not is_current` — under a what-if override the current
            # plan has its own real opt_result/lp_day_profile too (see the `is_current
            # and not whatif_active` gate above), so it renders from that hypothetical
            # LP schedule exactly like an alternative, not from the real-usage profile
            # in the `else` branch below.
            if lp_day_profile and (whatif_active or not is_current):
                # deferrable_per_device here is positioned exactly like the deferrable_loads
                # list passed into _calculate_plan_cost_with_battery_optimization above (its
                # N == len(deferrable_loads)) — so the same visible/hidden positions apply.
                hidden_positions = {
                    i for i, d in enumerate(deferrable_loads)
                    if d['sensor_id'] not in visible_sensor_ids
                }
                for slot in lp_day_profile:
                    h = slot['hour']
                    slot['home_load_kwh'] = round(home_load_hod_avg.get(h, 0.0), 4)
                    slot['solar_kwh']     = round(solar_hod_avg.get(h, 0.0), 4)
                    if hidden_positions and slot.get('deferrable_per_device'):
                        slot['deferrable_per_device'] = [
                            v for i, v in enumerate(slot['deferrable_per_device'])
                            if i not in hidden_positions
                        ]
                plan_optimization_results[plan_key]['hourly_profile'] = lp_day_profile
                plan_optimization_results[plan_key]['spikes'] = opt_result.get('spikes') or []
            else:
                profile = self._build_plan_hourly_profile(
                    hourly_day_profile, plan, avg_import_prices, avg_export_prices, start_date
                )
                for slot in profile:
                    h = slot['hour']
                    batt = battery_hod_avg.get(h, {})
                    slot['charge_kwh']     = round(batt.get('charge_kwh', 0.0), 4)
                    slot['discharge_kwh']  = round(batt.get('discharge_kwh', 0.0), 4)
                    slot['home_load_kwh']  = round(home_load_hod_avg.get(h, 0.0), 4)
                    slot['solar_kwh']      = round(solar_hod_avg.get(h, 0.0), 4)
                    slot['deferrable_kwh'] = round(deferrable_hod_avg.get(h, 0.0), 4)
                    # visible_hod_positions drops any device the user has hidden (see
                    # _deferrable_visibility()) — deferrable_hod_avg above is the summed
                    # total across ALL devices and is deliberately left untouched (that's
                    # real physical energy, still owed for), only the per-device breakdown
                    # a hidden device would otherwise draw its own bar/line in disappears.
                    slot['deferrable_per_device'] = [
                        round(deferrable_per_sensor_hod[ii].get(h, 0.0), 4)
                        for ii in visible_hod_positions
                        if ii < len(deferrable_per_sensor_hod)
                    ]
                    slot['soc_percent'] = round(soc_hod_avg.get(h, 0.0), 1)
                plan_optimization_results[plan_key]['hourly_profile'] = profile

                # Overlay actual historical battery behaviour onto the LP schedule,
                # in place. This used to *replace* the schedule with battery-only slots;
                # harmless while the current plan's bill items came from a separate
                # actual-usage path, but _compute_bill_items now reads this same
                # schedule for every plan, and slots stripped of their import/export
                # and rate fields zero out every line quantity while leaving the
                # total correct — an itemised bill of all-zero kWh.
                if battery_hod_avg and opt_result is not None:
                    for slot in opt_result.get('schedule') or []:
                        # battery_hod_avg is keyed by hour-of-day, not the step index
                        h = slot['local_hour']
                        batt = battery_hod_avg.get(h, {})
                        slot['charge_kwh']    = round(batt.get('charge_kwh', 0.0), 3)
                        slot['discharge_kwh'] = round(batt.get('discharge_kwh', 0.0), 3)
                        slot['soc_percent']   = round(soc_hod_avg.get(h, 0.0), 1)

            # ── Bill items ───────────────────────────────────────────────────────────
            if is_current and not plan.is_market_linked and not whatif_active:
                # Actual-usage path: energy_lines, FiT and conditional credits are all
                # derived from usage_data/export_data priced against the plan's own
                # tariff (opt_result is None here, so no LP-schedule branch can fire).
                # import_cost_actual only has to be non-None to select this path —
                # _compute_bill_items recomputes the real number itself from usage_data
                # (see its "Deliberately NO reconciliation plug" note below). export
                # stays sensor-priced only when export itself is spot-priced (a plan
                # can have a fixed import tariff but a dynamic FiT); otherwise it's
                # tariff-priced from actual export_data, same as import.
                # A window spanning a plan switch is priced per-segment against each
                # plan's own real usage (see _plan_history_segments); falls back to
                # the normal whole-window path (None) when there's no switch, or a
                # segment plan is market-linked (see
                # _compute_multi_segment_bill_items's docstring) — a PEA-eligible
                # segment (Flow Power) is handled, not a fallback trigger.
                bi = None
                if current_plan_segments:
                    bi = await self._compute_multi_segment_bill_items(
                        current_plan_segments, usage_data, grid_export_data,
                        export_fine_data, cl_devices, _dup_keys,
                        aemo_price_cache=_aemo_price_cache,
                        subhourly_archive=subhourly_archive,
                    )
                if bi is None:
                    export_actual = None
                    if plan.spot_export_pricing and self.export_price_sensor and grid_export_data:
                        export_actual = await self._calculate_cost_with_prices(
                            grid_export_data, self.export_price_sensor, "export"
                        )
                    bi = self._compute_bill_items(
                        plan, usage_data, grid_export_data, actual_days,
                        import_cost_actual=0.0,
                        export_credit_actual=export_actual,
                        comparison_total=None,
                        opt_result=None,
                        pea_result=pea_results.get(plan_key),
                        export_fine_data=export_fine_data,
                        cl_devices=cl_devices,
                        subhourly_archive=subhourly_archive,
                    )
                bd = plan_optimization_results[plan_key]['breakdown']
                bd['bill_items'] = bi
                bd['total'] = bi['total']
                bd['total_energy_cost'] = bi.get('total_energy_cost')
                if bd['total_energy_cost'] is None:
                    bd['total_energy_cost'] = round(
                        sum(l['amount'] for l in bi['energy_lines']) - bi['fit']['credit'], 2)
                bd['supply_charge'] = bi['supply']['amount']
                if bi.get('conditional_credits'):
                    bd['conditional_credits'] = bi['conditional_credits']
                plan_costs[plan_key] = bi['total']
            elif is_current and not whatif_active:
                pass  # market-linked current plan: already priced above from the sensor feed
            else:
                plan_optimization_results[plan_key]['breakdown']['bill_items'] = \
                    self._compute_bill_items(
                        plan,
                        usage_data,
                        grid_export_data,
                        actual_days,
                        comparison_total=plan_costs.get(plan_key),
                        opt_result=opt_result,
                        pea_result=pea_results.get(plan_key),
                        export_fine_data=export_fine_data,
                        cl_devices=cl_devices,
                        is_spot_priced=bool(spot_retail.get(plan_key)),
                    )

            # The current plan's headline cost now comes from actual metered usage
            # (see the Cost + Bill items sections above), not the LP's hypothetical
            # optimum — plan_costs[plan_key] was already set directly there.
            if is_current:
                current_plan_total = plan_costs[plan_key]
                # Take the energy component from the plan's own breakdown too. It is
                # surfaced as the `energy_cost` attribute on the current-plan cost
                # sensor.
                _current_bd = plan_optimization_results[plan_key].get('breakdown') or {}
                if 'total_energy_cost' in _current_bd:
                    current_plan_energy_cost = _current_bd['total_energy_cost']

            # ── Streaming callback ───────────────────────────────────────────────────
            if on_plan_ready:
                await on_plan_ready(plan_key, plan_optimization_results[plan_key], {
                    'current_plan_name': current_plan_name,
                    'alternative_plans': dict(plan_costs),
                    # Post-filter count (network-tariff-code/postcode eligibility
                    # already applied above) — the caller's own "plans_total" is
                    # captured from the raw, unfiltered catalogue before this
                    # method runs, so it overcounts by exactly however many plans
                    # get excluded here. Without this, a progress bar built from
                    # the caller's total can never reach 100%, looking permanently
                    # "stuck" a few plans short even after the run has genuinely
                    # completed (see GRIDLENS_CHECKLIST.md, 2026-09-30 — 3 ENGIE
                    # VPP Advantage network-tariff variants correctly excluded for
                    # this household's EA116, denominator still said 211 of 211).
                    'plans_total': len(all_plans_ordered),
                    'usage_days': actual_days,
                    'start_date': start_date.isoformat(),
                    'end_date': end_date.isoformat(),
                    'current_plan_total': current_plan_total or 0,
                    'energy_flows': energy_flows,
                    'deferrable_devices': [
                        {"name": d["name"], "sensor_id": d["sensor_id"]}
                        for d in deferrable_loads
                        if d["sensor_id"] in visible_sensor_ids
                    ],
                })

        # Restore the household's real battery config now that every plan (including
        # the current one, if a what-if override was active) has been priced.
        self.has_battery = _orig_has_battery
        self.battery_optimizer = _orig_battery_optimizer

        # Final current-plan total (fallback if current plan not in plan_costs).
        current_supply = (
            next((p.daily_supply_charge for p in self._get_plans()
                  if self._plan_key(p, _dup_keys) == current_plan_name), 1.342)
            * actual_days
        )
        if current_plan_total is None:
            current_plan_total = (
                plan_costs[current_plan_name]
                if current_plan_name and current_plan_name in plan_costs
                else current_plan_energy_cost + current_supply
            )

        # A known baseline beats any derived one — see baseline_total_override.
        if self.baseline_total_override is not None:
            current_plan_total = self.baseline_total_override
            if self.baseline_energy_override is not None:
                current_plan_energy_cost = self.baseline_energy_override

        # Calculate potential savings vs current plan
        savings = {}
        for plan_name, cost in plan_costs.items():
            savings[f"{plan_name}_vs_current"] = cost - current_plan_total

        # ── Per-period breakdown (Plan Comparison card's bill-boundary sections) ──
        # One entry per bill boundary: the plan actually held that period, priced
        # from that period's own actual usage (already computed above — reused,
        # not recomputed), plus every OTHER candidate plan re-priced against that
        # same period's own usage slice and ranked cheapest-first (see
        # _rank_plans_for_period — a real per-period LP solve, not a shortlist
        # approximated from the whole-window ranking, so a short/unusual period
        # can surface a different top plan than the window-wide comparison would).
        # A window with no plan-history switch in it still gets exactly one period
        # spanning the whole range, reusing the whole-window results computed
        # above with no extra LP solves — this is the only shape the Plan
        # Comparison card renders from; there's no separate flat/non-period view.
        multi_bi = None
        if current_plan_segments:
            _cur_bd = (plan_optimization_results.get(current_plan_name) or {}).get('breakdown') or {}
            _cur_bi = _cur_bd.get('bill_items') or {}
            if _cur_bi.get('is_multi_segment'):
                multi_bi = _cur_bi
            else:
                _LOGGER.info(
                    "Plan history spans multiple plans but the current-plan bill "
                    "wasn't segment-split (market-linked/PEA plan involved?) — "
                    "falling back to a single whole-window period.")

        periods = []
        if multi_bi:
            _period_total = len(current_plan_segments)
            for _period_idx, ((plan_name, seg_start, seg_end), seg_detail) in enumerate(zip(
                current_plan_segments, multi_bi['segments']
            ), start=1):
                # Ranking every candidate plan against a period's own usage slice is
                # `len(_candidate_plans)` more LP solves ON TOP of the whole-window
                # loop above, once per period — for a multi-period window this can
                # take real time with nothing to show for it on the stream, which is
                # exactly what tripped a "calculation stream failed" client-side
                # timeout during testing (a long silent gap with zero SSE writes
                # after the last 'plan' event). Report progress per plan priced so
                # the stream keeps writing throughout, not just during the
                # whole-window loop before it.
                async def _period_progress(done, total, _pi=_period_idx, _pt=_period_total):
                    if on_period_progress:
                        await on_period_progress(
                            f"Ranking alternatives for period {_pi}/{_pt} ({done}/{total} plans)",
                            done, total,
                        )
                ranked = [] if skip_period_alternatives else await self._rank_plans_for_period(
                    seg_start, seg_end, seg_detail['days'],
                    usage_data, grid_export_data, solar_data, true_load_data, deferrable_data,
                    deferrable_loads, spot_retail, export_fine_data, cl_devices,
                    _dup_keys, _candidate_plans, exclude_plan_name=plan_name,
                    progress_cb=_period_progress, aemo_price_cache=_aemo_price_cache,
                )
                periods.append({
                    'start_date': seg_start.isoformat(),
                    'end_date': seg_end.isoformat(),
                    'days': seg_detail['days'],
                    'current_plan_name': plan_name,
                    'current_plan_total': seg_detail['bill_items']['total'],
                    'current_plan_bill_items': seg_detail['bill_items'],
                    'alternatives': ranked,
                })
        else:
            periods.append({
                'start_date': start_date.isoformat(),
                'end_date': end_date.isoformat(),
                'days': actual_days,
                'current_plan_name': current_plan_name,
                'current_plan_total': current_plan_total,
                'current_plan_bill_items': (
                    (plan_optimization_results.get(current_plan_name) or {}).get('breakdown') or {}
                ).get('bill_items'),
                'alternatives': sorted(
                    (
                        {
                            'plan_key': k,
                            'total': (v.get('breakdown') or {}).get('total', plan_costs.get(k, 0)),
                            'breakdown': v.get('breakdown') or {},
                            'strategy': v.get('strategy'),
                            'plan_info': v.get('plan_info'),
                        }
                        for k, v in plan_optimization_results.items()
                        if k != current_plan_name
                    ),
                    key=lambda r: r['total'],
                ),
            })

        return {
            "current_plan_energy_cost": current_plan_energy_cost,
            "current_plan_monthly_fee": next(
                (p.monthly_subscription_fee for p in self._get_plans()
                 if self._plan_key(p, _dup_keys) == current_plan_name),
                0.0,
            ),
            "current_plan_total": current_plan_total,
            "current_plan_name": current_plan_name or self.baseline_label,
            # True when `current_plan_total` is the baseline handed in rather
            # than a plan priced from our own data — see
            # baseline_total_override. The UI must say so: the figure is still
            # the right thing to measure savings against, but there is no plan
            # card behind it to open.
            "baseline_is_external": self.baseline_total_override is not None,
            "alternative_plans": plan_costs,
            "plan_details": plan_optimization_results,  # New: detailed results for dashboard
            "periods": periods,  # One entry per bill boundary — see the comment above this return.
            "energy_flows": energy_flows,  # New: for energy flow visualization
            "deferrable_devices": [
                {"name": d["name"], "sensor_id": d["sensor_id"]}
                for d in deferrable_loads
                if d["sensor_id"] in visible_sensor_ids
            ],
            "usage_days": actual_days,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "calculation_date": datetime.now().isoformat(),
            # The household's REAL configured battery size (never the what-if
            # override — self.battery_capacity is untouched by it, and
            # self.has_battery is restored above before this dict is built), so
            # the What-If panel can default its battery input to "what I actually
            # have" rather than 0. 0 here genuinely means "no battery configured".
            "household_battery_kwh": self.battery_capacity if self.has_battery else 0.0,
            # Plans the usage source could not price honestly, each with its
            # reason — see the plan_filter block in this method. Empty on a
            # normal recorder-backed run. Carried through so the UI can say
            # "excluded, because…" instead of leaving them silently absent.
            "excluded_plans": self.excluded_plans or {},
            # Plan ids whose controlled-load line used the assumed rate rather
            # than one we hold for that plan. Empty unless cl_rate_fallback was
            # set. The UI must mark these — an assumed CL rate on a household
            # with most of its usage on that register can move a ranking.
            "cl_assumed_plans": sorted(self.cl_assumed_plans),
            # Present only to flag a "what if?" scenario to the frontend — every
            # dollar figure above (including the current plan's) is then a
            # hypothetical LP result, not a real bill. See `whatif_battery_kwh`/
            # `whatif_solar_pct` on this method.
            "whatif": (
                {
                    "battery_kwh": whatif_battery_kwh,
                    "solar_pct": whatif_solar_pct,
                }
                if whatif_active else None
            ),
            **savings,
        }

    async def _prepare_energy_flow_data(
        self,
        usage_data: list[dict],
        solar_data: list[dict],
        export_data: list[dict],
        start_time: datetime,
        end_time: datetime,
        precomputed_battery_data: list[dict] | None = None,
    ) -> dict:
        """Prepare energy flow data for dashboard visualization.
        
        Returns hourly data for first 24 hours in format for chart.
        """
        #Group all data by hour
        flows_by_hour = {}
        
        # Add grid import
        for d in usage_data:
            hour = d["timestamp"].replace(minute=0, second=0, microsecond=0)
            if hour not in flows_by_hour:
                flows_by_hour[hour] = {
                    "timestamp": hour.isoformat(),
                    "grid_import": 0,
                    "solar": 0,
                    "grid_export": 0,
                    "battery_charge": 0,
                    "battery_discharge": 0,
                }
            flows_by_hour[hour]["grid_import"] += d["value"]
        
        # Add solar
        for d in solar_data:
            hour = d["timestamp"].replace(minute=0, second=0, microsecond=0)
            if hour in flows_by_hour:
                flows_by_hour[hour]["solar"] += d["value"]
        
        # Add export
        for d in export_data:
            hour = d["timestamp"].replace(minute=0, second=0, microsecond=0)
            if hour in flows_by_hour:
                flows_by_hour[hour]["grid_export"] += d["value"]
        
        # Add battery data if available (use pre-fetched data to avoid a second DB query)
        if self.has_battery and self.battery_power_sensor:
            try:
                battery_data = precomputed_battery_data if precomputed_battery_data is not None \
                    else await self._get_battery_behavior(start_time, end_time)
                for d in battery_data:
                    hour = d["timestamp"].replace(minute=0, second=0, microsecond=0)
                    if hour in flows_by_hour:
                        # Accumulate battery data (don't replace)
                        flows_by_hour[hour]["battery_charge"] += d["charge_kwh"]
                        flows_by_hour[hour]["battery_discharge"] += d["discharge_kwh"]
            except Exception as e:
                _LOGGER.warning(f"Could not get battery data for flows: {e}")
        
        # Convert to list sorted by timestamp, take first 24 hours
        all_flows = sorted(flows_by_hour.values(), key=lambda x: x["timestamp"])
        hourly_flows = all_flows[:24]
        
        # Calculate summary from the HOURLY data (not cumulative sensors)
        summary = {
            "total_solar": round(sum(d["solar"] for d in hourly_flows), 1),
            "total_import": round(sum(d["grid_import"] for d in hourly_flows), 1),
            "total_export": round(sum(d["grid_export"] for d in hourly_flows), 1),
            "total_battery_charge": round(sum(d["battery_charge"] for d in hourly_flows), 1),
            "total_battery_discharge": round(sum(d["battery_discharge"] for d in hourly_flows), 1),
        }
        
        _LOGGER.warning(f"Energy flow summary (24h): {summary}")

        return {
            "hourly": hourly_flows,
            "summary": summary,
        }

    def _compute_demand_charge(
        self,
        plan,
        usage_data: list[dict],
        opt_result: dict | None,
        actual_days: int,
        tz,
        prefer_actual: bool = False,
    ) -> dict | None:
        """Return the demand-charge bill line, or None if it doesn't apply.

        Demand charges are billed on peak *kW*, not kWh: the highest average
        demand within the network's demand window over the billing period,
        charged at $/kW/day × days. Grid Lens works with hourly energy data, so
        peak kW is approximated as the maximum hourly grid-import kWh in the
        window (1 kWh over 1 h = 1 kW average). Sub-hourly spikes are averaged
        out, so this is a lower bound on the true metered demand.

        Two shapes come back:
        - legacy single line ``{label, peak_kw, rate_per_kw_per_day, days,
          amount, ...}`` — a plan on the network-level demand charge
          (``demand_window`` + ``demand_charge_per_kw_per_day``);
        - per-season ``{label, amount, days, approximate, source, lines:[...]}``
          — a plan carrying ``demand_periods`` (one sub-line per season/window,
          each itemised the way the retailer's bill does). ``amount`` is the sum.

        Gating: a plan carrying its own ``demand_periods`` stipulates the demand
        charge as part of its tariff structure — choosing the plan *is* being on
        that structure — so it's always priced, whatever ``has_demand_tariff``
        says. That config toggle is a fact about the customer's *current* DNSP
        meter/tariff class and gates only the LEGACY network-level charge below
        (which comes from the shared ``networks`` row). Without this split, a
        demand-tariff plan variant (e.g. Amber's "Smart Shift: Demand Tariff",
        whose only difference from plain "Smart Shift" is the demand charge)
        would rank identically to its non-demand sibling for anyone not currently
        on a demand meter — understating it exactly where it matters.
        """
        if not getattr(plan, 'demand_charge_active', False):
            return None

        periods = getattr(plan, 'demand_periods', None) or []
        if periods:
            return self._compute_demand_charge_periods(
                plan, periods, usage_data, opt_result, actual_days, tz, prefer_actual)

        # Legacy network-level demand charge: only bills if the customer's own
        # meter is on a demand tariff class (they tell us via the config toggle).
        if not self.has_demand_tariff:
            return None
        rate = getattr(plan, 'demand_charge_per_kw_per_day', 0.0) or 0.0
        if rate <= 0:
            return None

        window = getattr(plan, 'demand_window', None) or {}
        hours = window.get('hours', DEFAULT_DEMAND_WINDOW_HOURS)
        if hours == 'all':
            def hour_ok(_h):
                return True
        else:
            hset = set(hours)

            def hour_ok(h):
                return h in hset

        day_ok = _demand_days_predicate(window.get('days'), getattr(plan, 'plan_id', None))

        # Peak kW within the window. For optimised alternatives the LP dispatch
        # already reflects battery peak-shaving; for the current plan we use the
        # actual metered import. LP schedule slots carry their true local
        # hour/weekday (`local_hour`/`local_dow`, stamped in
        # _calculate_plan_cost_with_battery_optimization), so both filters apply
        # on either path.
        lp_schedule = opt_result.get('schedule', []) if opt_result else []
        opt_peak = opt_result.get('demand_peak_kw') if opt_result else None
        peak_kw = 0.0
        source = 'usage'
        if not prefer_actual and opt_peak is not None:
            # The LP solved the peak directly (weekday-aware window), so bill the
            # exact value it optimised against rather than re-scanning the schedule.
            peak_kw = opt_peak
            source = 'optimised-lp'
        elif not prefer_actual and lp_schedule:
            source = 'optimised'
            for step in lp_schedule:
                if hour_ok(step['local_hour']) and day_ok(step['local_dow']):
                    peak_kw = max(peak_kw, step.get('import_kwh', 0.0))
        else:
            for d in (usage_data or []):
                local_dt = d['timestamp'].astimezone(tz)
                if hour_ok(local_dt.hour) and day_ok(local_dt.weekday()):
                    peak_kw = max(peak_kw, d['value'])

        # Always emit the line for a demand-charge plan the user qualifies for —
        # even at a $0 peak — so a battery that fully shaves the peak is visibly
        # doing its job rather than silently dropping the whole line.
        return {
            'label': window.get('label') or 'Demand charge',
            'peak_kw': round(peak_kw, 3),
            'rate_per_kw_per_day': round(rate, 5),
            'days': actual_days,
            'amount': round(peak_kw * rate * actual_days, 2),
            'window_hours': hours,
            'time_range': format_window_range({'hours': hours, 'days': window.get('days', 'weekdays')}),
            'source': source,
            'approximate': True,
        }

    def _compute_demand_charge_periods(
        self, plan, periods: list[dict], usage_data: list[dict],
        opt_result: dict | None, actual_days: int, tz, prefer_actual: bool,
    ) -> dict:
        """Per-season demand charge — one bill sub-line per ``demand_periods``
        entry, itemised the way the retailer bills it. The current plan
        (``prefer_actual``) gets exact per-period peak-kW from actual metered
        usage; alternative plans get a single blended line off the LP dispatch
        (the LP schedule has no dates, so it can't be split by season).
        """
        # Billing span (local dates) — for counting how many days each season
        # actually covers in this bill.
        span_dates = sorted({d['timestamp'].astimezone(tz).date()
                             for d in (usage_data or [])})
        span_start = span_dates[0] if span_dates else None
        span_end = span_dates[-1] if span_dates else None

        def season_days(period: dict) -> int:
            if span_start is None:
                return actual_days
            season = period.get('season')
            if not season or not season.get('start') or not season.get('end'):
                return (span_end - span_start).days + 1
            n, day = 0, span_start
            while day <= span_end:
                probe = f"{day.month:02d}-{day.day:02d}"
                s, e = season['start'], season['end']
                if (s <= probe <= e) if s <= e else (probe >= s or probe <= e):
                    n += 1
                day += timedelta(days=1)
            return n

        covers = getattr(plan, 'demand_period_covers', None)

        def in_period(period: dict, local_dt) -> bool:
            if covers:
                return covers(period, local_dt)
            return True  # non-PlanFromData stand-in: no filtering

        lines: list[dict] = []
        if prefer_actual or not opt_result:
            # Current plan: exact per-period peak from actual metered usage.
            source = 'usage'
            for period in periods:
                peak = 0.0
                for d in (usage_data or []):
                    if in_period(period, d['timestamp'].astimezone(tz)):
                        peak = max(peak, d['value'])
                days = season_days(period)
                rate = float(period.get('rate_per_kw_per_day') or 0.0)
                lines.append({
                    'label': period.get('season_label') or 'Demand charge',
                    'peak_kw': round(peak, 3),
                    'rate_per_kw_per_day': round(rate, 5),
                    'days': days,
                    'amount': round(peak * rate * days, 2),
                    'time_range': format_window_range(period),
                    'season': period.get('season'),
                    'source': source,
                    'approximate': True,
                })
        else:
            # Alternative plan: the LP solved one peak against a union window
            # mask; report it as a single blended line (rate = day-weighted mean
            # across the seasons this bill touches). Exact per-season shaping of
            # the LP is deferred — see OPEN_ITEMS.
            source = 'optimised-lp' if opt_result.get('demand_peak_kw') is not None else 'optimised'
            peak = opt_result.get('demand_peak_kw')
            if peak is None:
                # Union of every period's hours-of-day, matched on each step's true
                # local hour (no date on the step, so season can't be applied here).
                union_hours: set[int] = set()
                for period in periods:
                    ph = period.get('hours')
                    if ph == 'all':
                        union_hours = set(range(24))
                        break
                    if ph:
                        union_hours |= set(ph)
                    elif period.get('start') and period.get('end'):
                        sh = int(str(period['start']).split(':')[0])
                        eh = int(str(period['end']).split(':')[0])
                        union_hours |= (set(range(sh, eh)) if eh > sh
                                        else set(range(sh, 24)) | set(range(0, eh)))
                peak = 0.0
                for step in opt_result.get('schedule', []) or []:
                    if step['local_hour'] in union_hours:
                        peak = max(peak, step.get('import_kwh', 0.0))
            tot_days = sum(season_days(p) for p in periods) or actual_days
            blended_rate = (
                sum(float(p.get('rate_per_kw_per_day') or 0.0) * season_days(p) for p in periods)
                / tot_days) if tot_days else 0.0
            lines.append({
                'label': 'Demand charge',
                'peak_kw': round(float(peak), 3),
                'rate_per_kw_per_day': round(blended_rate, 5),
                'days': tot_days,
                'amount': round(float(peak) * blended_rate * tot_days, 2),
                'time_range': None,
                'source': source,
                'approximate': True,
                'blended': True,
            })

        amount = round(sum(l['amount'] for l in lines), 2)
        return {
            'label': 'Demand charge',
            'amount': amount,
            'days': actual_days,
            'lines': lines,
            'source': lines[0]['source'] if lines else 'usage',
            'approximate': True,
        }

    # Cap bucketing and pooled-allowance sizing live in cap_periods.py, shared
    # with advisory/today_cash.py — the price chart's cost/credit bars price the
    # same capped tiers against the same plan, and a second copy of a retailer's
    # own rate structure is how the bars came to over-state every pooled cap.
    # Kept as thin methods because they read better at the call site below and
    # subclasses/tests may already reference them.
    _CAP_PERIOD_DAYS = CAP_PERIOD_DAYS

    _cap_bucket = staticmethod(cap_bucket)

    def _cap_allowance(self, cap: float, cap_period: str, cap_application: str,
                       period_days: int | None) -> float:
        """Total free kWh available to one cap key — see cap_periods.py."""
        return cap_allowance(cap, cap_period, cap_application, period_days)

    def _split_capped_kwh(
        self, plan, direction: str, local_dt, kwh: float,
        daily_used: dict, cap_labels: dict, period_days: int | None = None,
    ) -> list:
        """Split ``kwh`` at ``local_dt`` across a capped rate's free portion and
        its post-cap rate once ``daily_cap_kwh`` is exceeded for that calendar
        day (e.g. GloBird ZEROHERO's free-window 50 kWh/day import cap, or its
        15 kWh/day Super Export cap).

        ``daily_used`` accumulates free-tier kWh already consumed today per
        (direction, date, rate label) — callers share one dict across a whole
        bill calculation so the running total is correct, and it naturally
        resets per calendar day since the key includes the date.
        ``cap_labels`` collects a display label for any post-cap rate
        encountered, keyed by rounded rate, for callers that build energy
        line items from rate value alone.

        Returns ``[(rate, kwh_at_rate, tier_label), ...]`` — a single-element
        list when the matched rate has no cap (the common case).
        ``tier_label`` is the matched rate definition's own label (or the
        cap-split "… (first/after N kWh/day)" wording for a capped tier), and
        is what callers key their bill-line buckets by. It can be None for a
        plan whose rate lookup declares no label; keying on rate value alone
        is wrong whenever two tiers share a rate (see `tier_time_ranges`).
        """
        get_info = plan.get_import_rate_info if direction == "import" else plan.get_export_rate_info
        info = get_info(local_dt)
        rate = info["rate"]
        cap = info.get("daily_cap_kwh")
        after_rate = info.get("rate_after_cap")
        if kwh <= 0 or not cap or after_rate is None:
            return [(rate, kwh, info.get("label") or None)]

        label = info.get("label") or "Energy"
        cap_period = info.get("cap_period") or "day"
        cap_application = info.get("cap_application") or "strict"
        # A pooled cap has ONE bucket for the whole bill, so the key carries no
        # time component and unused allowance carries across days.
        bucket = (None if cap_application == "pooled"
                  else self._cap_bucket(cap_period, local_dt))
        key = (direction, bucket, label)
        allowance = self._cap_allowance(cap, cap_period, cap_application,
                                        period_days)
        used = daily_used.get(key, 0.0)
        remaining = max(0.0, allowance - used)
        free_kwh = min(kwh, remaining)
        over_kwh = kwh - free_kwh
        daily_used[key] = used + free_kwh

        # Bill line items must read like the retailer's own wording, so the
        # unit follows cap_period and pooling is named rather than implied.
        unit = {"day": "kWh/day", "week": "kWh/week", "month": "kWh/month",
                "quarter": "kWh/quarter", "year": "kWh/year",
                "billing_period": "kWh/bill"}.get(cap_period, "kWh/day")
        pooled_note = " avg" if cap_application == "pooled" else ""
        base = cap_label_base(label)
        parts = []
        if free_kwh > 1e-9:
            free_label = f"{base} (first {cap:g} {unit}{pooled_note})"
            parts.append((rate, free_kwh, free_label))
            cap_labels.setdefault(round(rate, 4), free_label)
        if over_kwh > 1e-9:
            over_label = f"{base} (after {cap:g} {unit}{pooled_note})"
            parts.append((after_rate, over_kwh, over_label))
            cap_labels.setdefault(round(after_rate, 4), over_label)
        return parts

    def _lp_step_tier_resolver(self, plan, direction: str):
        """Return ``resolve(step, rate_field) -> tier_label | None`` for an LP
        schedule's steps.

        An LP step carries numbers, not tier identity: ``import_rate`` is the
        rate the solver priced that hour at, and two tiers of the same plan can
        share a rate (AGL Battery Rewards' 3c morning-peak and 3c off-peak FiT
        windows). Bucketing bill lines by rate value alone therefore merges
        them. This asks the plan itself which rate definition was in force at
        the step's own local datetime — stamped as ``local_dt`` when the
        schedule was built, because a seasonal window needs the date and a bare
        elapsed-hour index drifts across DST.

        Returns None (bucket stays unlabelled, old rate-keyed behaviour) when
        the step has no ``local_dt``, when the plan declares no label, or when
        the tier's own rate disagrees with the step's — the latter being the
        real "blended rate" case, where ``blended_hour_rate`` averaged two
        half-hour rates across a window boundary and the hour genuinely belongs
        to no single tier.
        """
        get_info = (plan.get_import_rate_info if direction == "import"
                    else plan.get_export_rate_info)

        def resolve(step: dict, rate_field: str) -> str | None:
            iso = step.get('local_dt')
            if not iso:
                return None
            try:
                local_dt = datetime.fromisoformat(iso)
            except (TypeError, ValueError):
                return None
            try:
                info = get_info(local_dt)
            except Exception:  # a plan's own lookup must never break the bill
                return None
            label = info.get('label') or None
            if label is None:
                return None
            step_rate = step.get(rate_field)
            if step_rate is None:
                return None
            # A cap-split tranche is priced at the tier's post-cap rate, which
            # is still that tier — accept either side of the cap.
            tier_rates = {round(float(info['rate']), 4)}
            if info.get('rate_after_cap') is not None:
                tier_rates.add(round(float(info['rate_after_cap']), 4))
            return label if round(float(step_rate), 4) in tier_rates else None

        return resolve

    def _archived_fine_records(
        self, day_iso: str, direction: str, subhourly_archive: dict | None, tz,
    ) -> list | None:
        """Synthetic 5-minute-equivalent records for one local day, reconstructed
        from GridLens's own plan-agnostic sub-hourly archive
        (subhourly_energy_archive.py) — or None if that day isn't archived.

        Returned in the same shape `_get_usage_data` gives (`timestamp`/`value`),
        so callers can feed them through the exact per-record cap/window
        resolution (`_split_capped_kwh`) a live 5-minute reading would get. Unlike
        the first version of this archive, there is no plan check here: the
        archive stores raw energy per 30-minute slot, not a rate-bucketed split,
        so it's equally valid for pricing the plan actually held that day, a
        later version of the same plan, or a different plan being ranked as an
        alternative — see that module's docstring for why the redesign happened.
        """
        if not subhourly_archive:
            return None
        entry = subhourly_archive.get(day_iso)
        if not entry:
            return None
        slots = entry.get(direction)
        if not slots:
            return None
        try:
            y, m, d = (int(x) for x in day_iso.split('-'))
            day_start = datetime(y, m, d, tzinfo=tz)
        except ValueError:
            return None
        out = []
        for i, kwh in enumerate(slots):
            if kwh <= 1e-9:
                continue
            local_dt = day_start + timedelta(minutes=_ARCHIVE_SLOT_MINUTES * i)
            out.append({"timestamp": local_dt.astimezone(timezone.utc), "value": kwh})
        return out

    async def _get_subhourly_archive_days(self, start_date: datetime, end_date: datetime) -> dict:
        """Archived per-day sub-hourly kWh (subhourly_energy_archive.py) covering
        [start_date, end_date), keyed by ISO date. Best-effort: any failure (archive
        not wired for this entry, storage error) returns {} and callers fall back to
        deriving the split from recorder data exactly as before this existed."""
        archive = self.hass.data.get(DOMAIN, {}).get(f"{self.entry.entry_id}_subhourly_energy_archive")
        if archive is None:
            return {}
        try:
            days = await archive.async_get_range(start_date.date(), end_date.date())
        except Exception as exc:  # noqa: BLE001 — a broken archive must not kill the calc
            _LOGGER.debug("Sub-hourly energy archive lookup failed: %s", exc)
            return {}
        return self._slice_archive(days, start_date, end_date)

    @staticmethod
    def _slice_archive(archive: dict | None, start: datetime, end: datetime) -> dict:
        """Archive days whose local date falls in [start, end).

        `async_get_range` is inclusive of its end day, so a window ending at
        local midnight (the usual `end_date=<day after>T00:00`) used to pull in
        one extra whole day, which was then priced on top of the period: +1.95 kWh
        import and ~20 kWh export on the owner's 8 Nov–7 Dec AGL bill
        (2026-12-11). The same slice gives each plan-switch segment only its own
        days. Before this, every segment got the whole window's archive and
        priced archived days once per segment.
        """
        if not archive:
            return {}
        tz = local_tz()
        first = start.astimezone(tz).date().isoformat()
        last = (end.astimezone(tz) - timedelta(microseconds=1)).date().isoformat()
        return {k: v for k, v in archive.items() if first <= k <= last}

    def _calculate_actual_conditional_credits(
        self, plan, usage_data: list[dict], actual_days: int,
    ) -> tuple[float, dict]:
        """Evaluate a plan's conditional day-credits (e.g. GloBird ZEROHERO's
        $1/day for <=0.03 kWh/hour import, 6-9pm) against ACTUAL historical
        import rather than the LP's hypothetical dispatch. Used only for the
        plan the household is actually on: real behaviour, not an optimizer's
        plan, determines whether the credit was earned each day.

        Returns (total_amount, per_credit_detail) — detail mirrors
        RetailerPlan.get_display_breakdown()'s 'conditional_credits' shape
        (amount/days_earned/days_total per label) so both code paths render
        identically on the dashboard.
        """
        from collections import defaultdict
        tz = local_tz()

        credit_defs = plan.get_conditional_credits()
        if not credit_defs or not usage_data:
            return 0.0, {}

        total = 0.0
        detail: dict = {}
        for credit in credit_defs:
            window = credit.get("window") or {}
            threshold = float(credit.get("threshold_kwh") or 0.0)
            amount_per_day = float(credit.get("amount_per_day") or 0.0)
            label = credit.get("label", "Conditional Credit")

            hourly_kwh: dict = defaultdict(float)  # (date_ordinal, hour) -> kWh
            for d in usage_data:
                local_dt = d["timestamp"].astimezone(tz)
                if PlanFromData._in_window(window, local_dt):
                    hourly_kwh[(local_dt.date().toordinal(), local_dt.hour)] += d["value"]

            hours_by_day: dict = defaultdict(set)
            for (day_ord, hour) in hourly_kwh:
                hours_by_day[day_ord].add(hour)

            days_earned = 0
            for day_ord, hours_present in hours_by_day.items():
                if all(hourly_kwh[(day_ord, h)] <= threshold for h in hours_present):
                    days_earned += 1
            days_total = len(hours_by_day)

            if days_total:
                amount = round(days_earned * amount_per_day, 2)
                total += amount
                detail[label] = {
                    "amount": amount,
                    "days_earned": days_earned,
                    "days_total": days_total,
                    "time_range": format_window_range(window),
                }
        return round(total, 2), detail

    @staticmethod
    def _slice_by_time(records: list[dict], seg_start: datetime, seg_end: datetime) -> list[dict]:
        """Records with seg_start <= timestamp < seg_end, same half-open convention
        as the segment boundaries from _plan_history_segments."""
        if not records:
            return records
        return [r for r in records if seg_start <= r['timestamp'] < seg_end]

    def _segment_pea_result(
        self, seg_plan, seg_usage: list[dict], seg_start: datetime, seg_end: datetime,
        aemo_price_cache: dict[str, list[dict]] | None,
    ) -> dict | None:
        """PEA credit (Flow Power's Price Efficiency Adjustment) for one segment's
        own usage slice, from the same whole-window 5-min AEMO price series the
        main per-plan loop already fetched (see calculate_plan_costs' PEA section
        above) — sliced down to this segment's own time range rather than
        re-fetched, since the whole-window series already covers it. Returns None
        for a plan with no `aemo_price_sensor`, or if that sensor's series wasn't
        fetched/available (logged, not silently substituted with a wrong credit).
        """
        aemo_sensor = getattr(seg_plan, 'aemo_price_sensor', None)
        if not aemo_sensor:
            return None
        price_series = (aemo_price_cache or {}).get(aemo_sensor)
        if not price_series:
            _LOGGER.warning(
                "%s needs PEA pricing from %s for %s–%s but no price series was "
                "fetched for it; that segment's bill omits the PEA credit",
                seg_plan.plan_name, aemo_sensor, seg_start.date(), seg_end.date())
            return None
        seg_prices = self._slice_by_time(price_series, seg_start, seg_end)
        bpea = getattr(seg_plan, 'bpea', 0.017)
        return self._compute_pea_credit(seg_usage, seg_prices, bpea)

    async def _compute_multi_segment_bill_items(
        self,
        segments: list[tuple[str, datetime, datetime]],
        usage_data: list[dict],
        export_data: list[dict],
        export_fine_data: list[dict] | None,
        cl_devices: list[dict],
        dup_keys: set[str],
        aemo_price_cache: dict[str, list[dict]] | None = None,
        subhourly_archive: dict | None = None,
    ) -> dict | None:
        """Actual-usage bill items for a window that spans one or more plan
        switches: each segment is priced against its OWN real usage slice and
        its OWN plan's tariff (via the normal single-plan _compute_bill_items),
        then the dollar totals are summed. See _plan_history_segments.

        Deliberately does NOT try to merge each segment's itemised energy_lines
        into one blended line-per-rate table — a "Peak" line from GloBird and a
        "Peak" line from AGL are different rates for different plans, and
        merging them would show a line that matches nothing on either real
        bill (see CLAUDE.md's bill-breakdown-must-match-a-real-bill principle).
        Instead each segment's own full bill_items sits under 'segments' for
        an itemised per-period view; the top-level fields are the roll-up sum.

        A PEA-eligible segment (Flow Power) gets its own sliced PEA credit — see
        _segment_pea_result. Returns None (caller falls back to the whole-window
        path) only if a segment's plan is `is_market_linked` (sensor-priced
        import/export, not tariff-priced — a different mechanism PEA-slicing
        doesn't help with) or isn't in the current plan catalogue at all.
        """
        all_plans = self._get_plans()
        seg_details = []
        for plan_name, seg_start, seg_end in segments:
            seg_plan = next(
                (p for p in all_plans if self._plan_key(p, dup_keys) == plan_name), None
            )
            if seg_plan is None:
                _LOGGER.warning(
                    "Plan history names '%s' for %s–%s but it's not in the current "
                    "plan catalogue; falling back to the whole-window current-plan path",
                    plan_name, seg_start.date(), seg_end.date())
                return None
            if seg_plan.is_market_linked:
                _LOGGER.info(
                    "%s (%s–%s) is market-linked (sensor-priced); multi-segment actual "
                    "billing doesn't support that yet, falling back to whole-window pricing",
                    plan_name, seg_start.date(), seg_end.date())
                return None
            seg_days = round((seg_end - seg_start).total_seconds() / 86400)
            if seg_days <= 0:
                continue
            seg_usage = self._slice_by_time(usage_data, seg_start, seg_end)
            seg_export = self._slice_by_time(export_data, seg_start, seg_end)
            seg_export_fine = self._slice_by_time(export_fine_data or [], seg_start, seg_end)
            seg_export_actual = None
            if seg_plan.spot_export_pricing and self.export_price_sensor and seg_export:
                seg_export_actual = await self._calculate_cost_with_prices(
                    seg_export, self.export_price_sensor, "export"
                )
            seg_pea = self._segment_pea_result(seg_plan, seg_usage, seg_start, seg_end, aemo_price_cache)
            bi = self._compute_bill_items(
                seg_plan, seg_usage, seg_export, seg_days,
                import_cost_actual=0.0,
                export_credit_actual=seg_export_actual,
                pea_result=seg_pea,
                export_fine_data=seg_export_fine,
                cl_devices=cl_devices,
                subhourly_archive=self._slice_archive(subhourly_archive, seg_start, seg_end),
            )
            seg_details.append({
                'plan_name': plan_name,
                'start_date': seg_start.isoformat(),
                'end_date': seg_end.isoformat(),
                'days': seg_days,
                'bill_items': bi,
            })

        if not seg_details:
            return None

        total = round(sum(d['bill_items']['total'] for d in seg_details), 2)
        total_energy_cost = round(sum(
            sum(l['amount'] for l in d['bill_items']['energy_lines']) - d['bill_items']['fit']['credit']
            for d in seg_details
        ), 2)
        gross_charges = round(sum(d['bill_items']['gross_charges'] for d in seg_details), 2)
        gst_included = round(sum(d['bill_items']['gst_included'] for d in seg_details), 2)
        total_ex_gst = round(sum(d['bill_items']['total_ex_gst'] for d in seg_details), 2)
        supply_amount = round(sum(d['bill_items']['supply']['amount'] for d in seg_details), 2)
        fit_credit = round(sum(d['bill_items']['fit']['credit'] for d in seg_details), 2)
        fit_kwh = round(sum(d['bill_items']['fit']['kwh'] for d in seg_details), 4)
        plan_names = ", ".join(dict.fromkeys(d['plan_name'] for d in seg_details))  # de-duped, order kept

        return {
            'is_multi_segment': True,
            'segments': seg_details,
            'supply': {'amount': supply_amount, 'days': sum(d['days'] for d in seg_details)},
            'fit': {'credit': fit_credit, 'kwh': fit_kwh, 'total_export_kwh': fit_kwh, 'lines': []},
            'energy_lines': [],
            'conditional_credits': None,
            'gross_charges': gross_charges,
            'gst_included': gst_included,
            'total_ex_gst': total_ex_gst,
            'total': total,
            'total_energy_cost': total_energy_cost,
            'note': (
                f"Spans a plan change ({plan_names}) — see 'segments' for the real "
                f"itemised bill from each period; the totals above are the sum."
            ),
        }

    async def _price_plan_for_period(
        self,
        plan,
        seg_start: datetime,
        seg_end: datetime,
        seg_days: int,
        usage_data: list[dict],
        export_data: list[dict],
        solar_data: list[dict],
        base_load_data: list[dict],
        deferrable_loads: list[dict],
        spot_series,
        export_fine_data: list[dict] | None,
        cl_devices: list[dict],
        aemo_price_cache: dict[str, list[dict]] | None = None,
    ) -> dict:
        """Price ONE plan over an arbitrary window — the same LP-optimised-battery
        (or simple, if no battery) alternative-plan pricing the main per-plan loop
        above uses for the whole comparison window, just scoped to whatever data
        slice the caller passes in. Shared by that whole-window loop (called with
        the whole window's unsliced data — see the `periods` construction at the
        end of calculate_plan_costs) and _rank_plans_for_period (segment-sliced
        data), so the two pricing paths can't drift apart.

        Deliberately doesn't build an hourly_profile/spikes — those are chart-only
        fields a compact per-period contender card doesn't render, and computing
        them needs the whole-window hour-of-day averages this function never
        receives. A PEA-eligible plan (Flow Power) gets its own sliced PEA credit
        via _segment_pea_result, same as the current-plan segment path.
        """
        if self.has_battery and self.battery_optimizer and solar_data:
            cost, opt_result = await self._calculate_plan_cost_with_battery_optimization(
                plan, solar_data, base_load_data, export_data,
                deferrable_loads=deferrable_loads, spot_series=spot_series,
            )
            fixed_credit = getattr(plan, 'fixed_daily_credit', 0.0) * seg_days
            total = cost - fixed_credit
            pea_result = self._segment_pea_result(plan, usage_data, seg_start, seg_end, aemo_price_cache)
            bi = self._compute_bill_items(
                plan, usage_data, export_data, seg_days,
                comparison_total=total, opt_result=opt_result, pea_result=pea_result,
                export_fine_data=export_fine_data, cl_devices=cl_devices,
                is_spot_priced=bool(spot_series),
            )
        else:
            total = self._calculate_plan_cost_simple(base_load_data, plan, spot_series=spot_series)
            total -= getattr(plan, 'fixed_daily_credit', 0.0) * seg_days
            bi = {'total': round(total, 2), 'note': 'No battery optimisation available for this period'}
        return {
            'total': round(total, 2),
            'breakdown': {'bill_items': bi, 'total': round(total, 2)},
            'strategy': plan.describe_strategy(),
            'plan_info': plan.get_plan_info(),
        }

    async def _rank_plans_for_period(
        self,
        seg_start: datetime,
        seg_end: datetime,
        seg_days: int,
        usage_data: list[dict],
        export_data: list[dict],
        solar_data: list[dict],
        true_load_data: list[dict],
        deferrable_data: list[dict],
        deferrable_loads: list[dict],
        spot_retail: dict,
        export_fine_data: list[dict] | None,
        cl_devices: list[dict],
        dup_keys: set[str],
        candidate_plans: list,
        exclude_plan_name: str | None,
        progress_cb=None,  # async callable(done, total) — called after each plan priced
        aemo_price_cache: dict[str, list[dict]] | None = None,
    ) -> list[dict]:
        """Price every candidate plan against ONE period's own usage slice and
        return them ranked cheapest-first — the "top N contenders for that
        period" the Plan Comparison card shows under each bill-boundary section.
        Deliberately a real per-period LP solve for every plan, not a shortlist
        approximated from the whole-window ranking: a short or unusual period can
        genuinely favour a different plan than the whole window would suggest.

        ``progress_cb``, when given, fires after every plan — this loop can run
        for a genuinely long time (another full LP pass per period on top of the
        whole-window loop) with nothing else on the stream to show for it
        otherwise, which is what tripped a client-side "stream failed" timeout
        during testing (see calculate_plan_costs' `periods` construction).
        """
        seg_usage = self._slice_by_time(usage_data, seg_start, seg_end)
        seg_export = self._slice_by_time(export_data, seg_start, seg_end)
        seg_solar = self._slice_by_time(solar_data, seg_start, seg_end) if solar_data else []
        seg_true_load = self._slice_by_time(true_load_data, seg_start, seg_end)
        seg_deferrable = self._slice_by_time(deferrable_data, seg_start, seg_end) if deferrable_data else []
        seg_base_load = self._subtract_ev_from_load(seg_true_load, seg_deferrable)
        seg_export_fine = self._slice_by_time(export_fine_data or [], seg_start, seg_end)

        results = []
        priceable = [p for p in candidate_plans if self._plan_key(p, dup_keys) != exclude_plan_name]
        for i, plan in enumerate(priceable, start=1):
            plan_key = self._plan_key(plan, dup_keys)
            try:
                r = await self._price_plan_for_period(
                    plan, seg_start, seg_end, seg_days, seg_usage, seg_export, seg_solar, seg_base_load,
                    deferrable_loads, spot_retail.get(plan_key), seg_export_fine, cl_devices,
                    aemo_price_cache=aemo_price_cache,
                )
            except Exception:
                _LOGGER.exception(
                    "Failed pricing %s for period %s–%s; leaving it out of that "
                    "period's ranking rather than failing the whole calculation",
                    plan_key, seg_start.date(), seg_end.date())
            else:
                results.append({'plan_key': plan_key, **r})
            if progress_cb:
                await progress_cb(i, len(priceable))
        results.sort(key=lambda r: r['total'])
        return results

    def _compute_bill_items(
        self,
        plan,
        usage_data: list[dict],
        export_data: list[dict],
        actual_days: int,
        import_cost_actual: float = None,
        export_credit_actual: float = None,
        comparison_total: float = None,
        opt_result: dict = None,
        pea_result: dict = None,
        export_fine_data: list[dict] = None,
        cl_devices: list[dict] = None,
        is_spot_priced: bool = False,
        subhourly_archive: dict | None = None,
    ) -> dict:
        """Return itemised bill breakdown matching Australian electricity bill format.

        All amounts are inc-GST (Australian advertised rates include GST).
        GST only applies to charges actually purchased from the retailer (energy,
        supply, subscription, demand, controlled load — gross_charges); FiT, VPP,
        PEA and conditional credits are not a taxable supply and carry no GST
        component. 'gst_included' is therefore gross_charges / 11, not total / 11;
        'total_ex_gst' is 'total' with that same GST component subtracted out, so
        a bill that itemises ex-GST (or shows a 3-line ex-GST/GST/inc-GST summary)
        can still be reconciled against ours line-for-line.

        For LP-optimised plans, opt_result is used so the quantities reflect the
        solver's dispatch (not historical data).
        """
        from collections import defaultdict
        tz = local_tz()

        # Human time-range per tier (e.g. "2pm–8pm (weekdays)"), keyed by
        # (label, round(rate, 4)) — the same tier key every energy_lines/
        # fit_lines bucket uses, so two tiers sharing a rate keep their own
        # window string. The *_time_ranges pair below is the rate-only
        # fallback for buckets with no tier identity (see tier_key /
        # tier_label_and_range above). Flat all-hours rates are simply absent
        # from both — see retailer_plans.rate_time_ranges.
        import_def_list = plan.get_import_rate_defs()
        export_def_list = plan.get_export_rate_defs()
        import_tier_ranges = tier_time_ranges(import_def_list)
        export_tier_ranges = tier_time_ranges(export_def_list)
        import_time_ranges = rate_time_ranges(import_def_list)
        export_time_ranges = rate_time_ranges(export_def_list)
        # Import tiers the plan declares, so a tier this period's usage never
        # touched still renders a zero line — which the rate-value-keyed
        # `rate_to_label` probe already did before tier keying, so this keeps
        # that. Export deliberately has no equivalent; see fit_all_keys below.
        import_declared_keys = declared_tier_keys(import_def_list)
        credit_time_ranges = {
            c.get('label', 'Conditional Credit'): format_window_range(c.get('window') or {})
            for c in plan.get_conditional_credits()
        }

        # Shared across the import and export sections below so a plan with a
        # capped rate on both directions (e.g. GloBird ZEROHERO) tracks each
        # independently; keyed by (direction, date, label) so the free
        # allowance naturally resets each calendar day.
        daily_used: dict = {}
        cap_labels: dict = {}
        # Deliberately a SEPARATE dict from cap_labels, keyed by rate value only
        # (no direction) — an import tier and an export tier can land on the same
        # rate (e.g. GloBird's 0c Free Window import vs 0c No-Feed-in export), and
        # cap_labels.setdefault() would let whichever direction is processed first
        # silently win the other's label. See feedback_capped_rate_labels memory.
        export_cap_labels: dict = {}

        supply_amount = round(plan.daily_supply_charge * actual_days, 2)
        subscription_fee = getattr(plan, 'monthly_subscription_fee', 0.0)
        subscription_amount = round(subscription_fee * actual_days / 30.44, 2) if subscription_fee else 0.0

        # lp_schedule is always populated from opt_result when available.
        # import_cost_actual (set only for the current plan) takes priority over LP for bill items.
        lp_schedule = opt_result.get('schedule', []) if opt_result else []

        if import_cost_actual is not None:
            # Current plan: build tier breakdown from actual usage + plan's rate structure.
            # import_cost_actual is the sensor-verified authoritative total cost.
            total_import_kwh = 0.0
            total_export_kwh = sum(d["value"] for d in export_data) if export_data else 0.0
            tier_data: dict = defaultdict(lambda: {'kwh': 0.0, 'cost': 0.0})
            # GridLens's own sub-hourly archive (subhourly_energy_archive.py): a day
            # it covers is priced from real 30-minute-resolution energy instead of
            # this hourly loop — window-accurate for ANY plan (not just whichever
            # plan was actually held that day), since the archive stores raw
            # energy, not a rate-bucketed split. covered_hours then lets the
            # hourly loop below skip exactly the hours already priced this way.
            #
            # Every archived slot is priced. An hour holds TWO 30-minute slots, so
            # covered_hours must not be consulted inside this loop: doing so (as
            # this did until 2026-12-11) priced only the first non-zero slot of
            # each hour and silently dropped the second — 165 kWh of real import
            # became 90 kWh on the owner's Nov–Dec AGL bill check.
            covered_hours: set = set()
            if subhourly_archive:
                for day_iso in subhourly_archive:
                    recs = self._archived_fine_records(day_iso, "import", subhourly_archive, tz)
                    if not recs:
                        continue
                    for d in recs:
                        local_dt = d['timestamp'].astimezone(tz)
                        covered_hours.add(local_dt.replace(minute=0, second=0, microsecond=0))
                        kwh = d['value']
                        total_import_kwh += kwh
                        for rate, part_kwh, tier_label in self._split_capped_kwh(
                                plan, "import", local_dt, kwh, daily_used, cap_labels,
                                actual_days):
                            key = tier_key(rate, tier_label)
                            tier_data[key]['kwh'] += part_kwh
                            tier_data[key]['cost'] += part_kwh * key[1]

            for d in (usage_data or []):
                local_dt = d['timestamp'].astimezone(tz)
                if local_dt.replace(minute=0, second=0, microsecond=0) in covered_hours:
                    continue  # already priced from the sub-hourly archive above
                kwh = d['value']
                total_import_kwh += kwh
                if kwh <= 1e-6:
                    continue
                for rate, part_kwh, tier_label in self._split_capped_kwh(
                        plan, "import", local_dt, kwh, daily_used, cap_labels,
                        actual_days):
                    key = tier_key(rate, tier_label)
                    tier_data[key]['kwh'] += part_kwh
                    tier_data[key]['cost'] += part_kwh * key[1]
            dummy_slots = [{'hour': h, 'import_kwh': 0.0, 'import_cost': 0.0,
                            'export_kwh': 0.0, 'export_credit': 0.0} for h in range(48)]
            dummy_sections = plan.get_display_breakdown({'schedule': dummy_slots}).get('sections', [])
            # cap_labels wins on collision — it explicitly names both the free/
            # under-cap and after-cap portions of a capped rate (e.g. "Free Window
            # (first 50 kWh/day)" vs "Free Window (after 50 kWh/day)") so the two
            # never render as the same indistinguishable label; the generic
            # dummy_sections probe only fills in tiers cap_labels doesn't cover.
            rate_to_label: dict = {**{round(s['rate'], 4): s['title']
                                   for s in dummy_sections if s.get('rate', 0) >= 0},
                                   **cap_labels}
            all_keys = sorted_tier_keys(
                set(tier_data.keys()) | import_declared_keys
                | _unlabelled_leftover_keys(rate_to_label, tier_data,
                                            import_declared_keys))
            if all_keys:
                energy_lines = []
                for key in all_keys:
                    lbl, rng = tier_label_and_range(
                        key, import_tier_ranges, import_time_ranges,
                        rate_to_label, 'Energy')
                    energy_lines.append({'label': lbl,
                                         'rate_c': round(key[1] * 100, 2),
                                         'kwh': round(tier_data[key]['kwh'], 2),
                                         'amount': round(tier_data[key]['cost'], 2),
                                         'time_range': rng})
                # Deliberately NO reconciliation plug here. This used to force
                # energy_lines[0] to absorb any gap between the summed rate×kWh and
                # import_cost_actual, which silently made one line's amount stop
                # equalling its own kwh × rate_c (and could even render it negative).
                # It also concealed the misprice it was papering over: the lines always
                # summed to the total, so the bill looked internally consistent. If a
                # caller ever reintroduces import_cost_actual, a divergence here means
                # the substituted price disagrees with the plan's own tariff — that
                # should surface, not get absorbed.
            else:
                energy_lines = [{'label': 'Energy', 'rate_c': 0,
                                 'kwh': round(total_import_kwh, 2),
                                 'amount': round(import_cost_actual, 2),
                                 'time_range': None}]

        elif lp_schedule and is_spot_priced:
            # Market-linked plan (Amber Smart Shift etc.): every LP hour is priced
            # at a different retail-from-RRP rate, so bucketing by rate value would
            # fragment "usage charges" into dozens of one-off lines that match
            # nothing on a real Amber bill (Amber itemises a single period total).
            # Collapse to one line at the period-average c/kWh. The per-hour rate
            # detail is on the "Average hourly price" chart instead.
            total_import_kwh = sum(s.get('import_kwh', 0.0) for s in lp_schedule)
            total_import_cost = sum(s.get('import_cost', 0.0) for s in lp_schedule)
            total_export_kwh = opt_result.get('total_export_kwh', 0.0)
            avg_c = (round(total_import_cost / total_import_kwh * 100, 2)
                     if total_import_kwh > 1e-9 else 0.0)
            energy_lines = [{
                'label': 'Spot import (period average)',
                'rate_c': avg_c,
                'kwh': round(total_import_kwh, 2),
                'amount': round(total_import_cost, 2),
                'time_range': None,
            }]

        elif lp_schedule:
            # LP-optimised plan: build energy lines from the LP schedule's per-slot
            # import_rate (which correctly applies weekday/weekend rates).  To also
            # show tiers where the optimizer achieved 0 grid import, we probe the
            # plan's full rate structure using a zero-kWh dummy schedule.
            #
            # Capped rates (e.g. GloBird ZEROHERO's 50 kWh/day free-window import cap):
            # the battery-dispatch solver (BatteryOptimizer, wired via import_caps/
            # export_caps built by retailer_plans.build_rate_caps) already tracks the
            # daily free-tier budget when deciding dispatch, and each schedule step
            # carries an explicit free/over-cap kWh split (import_cap_free_kwh /
            # import_cap_over_kwh) instead of one blended import_rate — bucket those
            # directly so a day that crosses the cap mid-hour doesn't fragment into an
            # odd one-off blended-rate tier.
            total_import_kwh = 0.0
            total_export_kwh = opt_result.get('total_export_kwh', 0.0)
            tier_data: dict = defaultdict(lambda: {'kwh': 0.0, 'cost': 0.0})
            # Tier identity for an LP step comes from the plan's own rate
            # definitions at the step's real local clock time (stamped as
            # 'local_hour'/'local_dow' when the schedule was built — a step's
            # bare 'hour' is an elapsed index that drifts across DST). A
            # blended rate straddling a window boundary matches no tier and
            # keys unlabelled, exactly as every step did before.
            step_tier = self._lp_step_tier_resolver(plan, "import")
            for step in lp_schedule:
                imp = step.get('import_kwh', 0.0)
                total_import_kwh += imp
                free = step.get('import_cap_free_kwh', 0.0)
                over = step.get('import_cap_over_kwh', 0.0)
                if free > 1e-9:
                    key = tier_key(step.get('import_cap_free_rate', 0.0),
                                   step_tier(step, 'import_cap_free_rate'))
                    tier_data[key]['kwh']  += free
                    tier_data[key]['cost'] += free * key[1]
                if over > 1e-9:
                    key = tier_key(step.get('import_cap_over_rate', 0.0),
                                   step_tier(step, 'import_cap_over_rate'))
                    tier_data[key]['kwh']  += over
                    tier_data[key]['cost'] += over * key[1]
                uncapped = imp - free - over
                if uncapped > 1e-6:
                    key = tier_key(step.get('import_rate', 0.0),
                                   step_tier(step, 'import_rate'))
                    tier_data[key]['kwh']  += uncapped
                    tier_data[key]['cost'] += uncapped * key[1]

            # Discover plan-defined rate tiers and their labels via a dummy schedule
            # (all-zero kWh, 48 h so days=2 avoids division-by-zero in some plans).
            dummy_slots = [{'hour': h, 'import_kwh': 0.0, 'import_cost': 0.0,
                            'export_kwh': 0.0, 'export_credit': 0.0} for h in range(48)]
            dummy_sections = plan.get_display_breakdown({'schedule': dummy_slots}).get('sections', [])
            # import_cap_labels (from build_rate_caps, carried on opt_result) wins on
            # collision — same precedence, and same reasoning, as the actual-usage
            # branch above: it explicitly names both the free/under-cap and
            # after-cap portions so they never render as the same indistinguishable
            # label. Import-only, deliberately — merging the export side's cap
            # labels here would leak e.g. "Happy Hour FiT (first N kWh/day)" into
            # this import mapping and, via all_rates below, into a phantom
            # zero-kWh energy_lines row (see build_rate_caps's docstring).
            rate_to_label: dict = {
                **{
                    round(s['rate'], 4): s['title']
                    for s in dummy_sections
                    if s.get('cost', 0) >= 0 and s.get('rate', 0) >= 0
                },
                **(opt_result.get('import_cap_labels', {}) if opt_result else {}),
            }

            all_keys = sorted_tier_keys(
                set(tier_data.keys()) | import_declared_keys
                | _unlabelled_leftover_keys(rate_to_label, tier_data,
                                            import_declared_keys))
            if all_keys:
                energy_lines = []
                for key in all_keys:
                    lbl, rng = tier_label_and_range(
                        key, import_tier_ranges, import_time_ranges,
                        rate_to_label, 'Energy')
                    energy_lines.append({
                        'label': lbl,
                        'rate_c': round(key[1] * 100, 2),
                        'kwh': round(tier_data[key]['kwh'], 2),
                        'amount': round(tier_data[key]['cost'], 2),
                        'time_range': rng,
                    })
            else:
                energy_lines = [{'label': 'Energy (grid)', 'rate_c': 0, 'kwh': 0.0, 'amount': 0.0,
                                 'time_range': None}]

        else:
            # Historical fallback (no LP result available)
            total_import_kwh = sum(d["value"] for d in usage_data) if usage_data else 0.0
            total_export_kwh = sum(d["value"] for d in export_data) if export_data else 0.0
            tier_data = defaultdict(lambda: {'kwh': 0.0, 'cost': 0.0})
            for d in usage_data:
                local_dt = d['timestamp'].astimezone(tz)
                for rate, part_kwh, tier_label in self._split_capped_kwh(
                        plan, "import", local_dt, d['value'], daily_used, cap_labels,
                        actual_days):
                    key = tier_key(rate, tier_label)
                    tier_data[key]['kwh'] += part_kwh
                    tier_data[key]['cost'] += part_kwh * rate

            # Positional off-peak/peak/shoulder naming, for a plan whose rate
            # lookup gave no labels at all. Keyed by rate value deliberately:
            # it's a heuristic over the DISTINCT RATES observed, and a tier
            # that already knows its own name never consults it (see
            # tier_label_and_range).
            sorted_rates = sorted({k[1] for k in tier_data})
            n = len(sorted_rates)
            label_map = {}
            if n == 0:
                energy_lines = [{'label': 'Energy (grid)', 'rate_c': 0, 'kwh': 0.0, 'amount': 0.0,
                                 'time_range': None}]
            elif n == 1:
                label_map[sorted_rates[0]] = 'Energy'
            elif n == 2:
                label_map[sorted_rates[0]] = 'Off-peak energy'
                label_map[sorted_rates[1]] = 'Peak energy'
            else:
                label_map[sorted_rates[0]] = 'Off-peak energy'
                label_map[sorted_rates[-1]] = 'Peak energy'
                for r in sorted_rates[1:-1]:
                    label_map[r] = 'Shoulder energy'
            # Prefer the real "(over cap)" label discovered while splitting,
            # over the generic off-peak/peak/shoulder positional heuristic.
            label_map.update({rk: lbl for rk, lbl in cap_labels.items()
                              if rk in sorted_rates})

            if n > 0:
                energy_lines = []
                for key in sorted_tier_keys(tier_data.keys()):
                    lbl, rng = tier_label_and_range(
                        key, import_tier_ranges, import_time_ranges,
                        label_map, 'Energy')
                    energy_lines.append({
                        'label': lbl,
                        'rate_c': round(key[1] * 100, 2),
                        'kwh': round(tier_data[key]['kwh'], 2),
                        'amount': round(tier_data[key]['cost'], 2),
                        'time_range': rng,
                    })

        # Controlled Load: move any CL-wired device's energy out of general consumption
        # and price it separately at this plan's flat CL rate. CL rates have no
        # time-window structure (see ControlledLoadRateIR/get_controlled_load_rate) —
        # unlike the tiered energy_lines above, WHEN the device drew that energy is
        # irrelevant to its cost, so a flat total-kWh price is exact, not an
        # approximation, regardless of the LP's own dispatch timing.
        #
        # The general-tier reduction below IS an approximation: a device's energy is
        # only removed from usage_data/lp_schedule to begin with when it's genuinely on
        # a separate register the main sensor never saw (the normal real case), so most
        # of the time there's nothing to reduce here. The "in_aggregate" case (a
        # hypothetical load currently mixed into the general reading, being evaluated
        # for a move to CL) has no real per-hour shape to subtract precisely — so it's
        # approximated as a uniform proportional reduction across every tier, rather
        # than interval-precise.
        cl_amount = 0.0
        cl_kwh_in_aggregate = 0.0
        cl_lines: list = []
        for device in (cl_devices or []):
            rate_info = plan.get_controlled_load_rate(device['register'])
            assumed = False
            if rate_info is None and self.cl_rate_fallback:
                # The user opted into one assumed CL rate so plans with no CL
                # rate of their own can be compared at all (see
                # self.cl_rate_fallback). Tagged, never silent: without the
                # tag this is indistinguishable from a published rate.
                rate_info = self.cl_rate_fallback.get(device['register'])
                assumed = rate_info is not None
                if assumed:
                    self.cl_assumed_plans.add(getattr(plan, 'plan_id', '') or '')
            if rate_info is None:
                continue  # this plan doesn't itemise this register — leave it in general consumption
            dev_kwh = device['daily_kwh'] * actual_days
            dev_cost = dev_kwh * float(rate_info['rate'])
            dev_supply = float(rate_info.get('daily_supply_charge') or 0.0) * actual_days
            cl_lines.append({
                'label': (f"Controlled Load — {device['name']}"
                          + (" (assumed rate)" if assumed else "")),
                'register': device['register'],
                'rate_c': round(float(rate_info['rate']) * 100, 2),
                'kwh': round(dev_kwh, 2),
                'amount': round(dev_cost + dev_supply, 2),
                'rate_assumed': assumed,
            })
            cl_amount += dev_cost + dev_supply
            if device.get('in_aggregate'):
                cl_kwh_in_aggregate += dev_kwh
        cl_amount = round(cl_amount, 2)

        if cl_kwh_in_aggregate > 1e-9 and total_import_kwh > 1e-9:
            keep_ratio = max(0.0, (total_import_kwh - cl_kwh_in_aggregate) / total_import_kwh)
            for line in energy_lines:
                line['kwh'] = round(line['kwh'] * keep_ratio, 2)
                line['amount'] = round(line['amount'] * keep_ratio, 2)
            total_import_kwh *= keep_ratio

        # FiT: priority order:
        #   1. Current plan with spot export (Amber-as-current): use actual sensor credit
        #   2. LP-optimised non-current plan: use solver's per-step export credit
        #   3. Current plan with fixed FiT: apply plan's own export tariff to actual export_data
        # Bucketed by TIER (fit_tier_data, keyed (label, rate) — see tier_key),
        # same as energy_lines above, so the bill shows one line per FiT
        # tier/window (e.g. GloBird's "Super Export top up" separate from its
        # base "Solar/Generation Feed in" line, or AGL Battery Rewards' three
        # evening-peak/morning-peak/off-peak FiT lines, two of which share a
        # rate) instead of one blended average-rate line that doesn't
        # correspond to anything printed on a real bill — the whole point
        # being to let a customer tick this off against their actual retailer
        # bill line by line.
        fit_tier_data: dict = defaultdict(lambda: {'kwh': 0.0, 'cost': 0.0})
        _SPOT_FIT_KEY = (None, -1.0)   # sentinel tier: a continuously-variable spot price
        _spot_fit_avg_c = None  # set on the LP spot path, for a labelled average line
        if export_credit_actual is not None and getattr(plan, 'spot_export_pricing', False):
            # Spot-priced export for the current plan (e.g. Amber): use sensor's
            # actual credit as a single line — there's no fixed rate/window to
            # itemise a continuously-variable spot price against.
            if total_export_kwh > 1e-9:
                fit_tier_data[_SPOT_FIT_KEY]['kwh'] = total_export_kwh
                fit_tier_data[_SPOT_FIT_KEY]['cost'] = export_credit_actual
        elif lp_schedule and export_credit_actual is None and is_spot_priced:
            # LP-optimised market-linked plan: one spot feed-in line at the
            # period-average c/kWh (same reasoning as the import branch above).
            tot_kwh = sum(s.get('export_kwh', 0.0) for s in lp_schedule)
            tot_cost = sum(s.get('export_credit', 0.0) for s in lp_schedule)
            if tot_kwh > 1e-9:
                fit_tier_data[_SPOT_FIT_KEY]['kwh'] = tot_kwh
                fit_tier_data[_SPOT_FIT_KEY]['cost'] = tot_cost
                _spot_fit_avg_c = round(tot_cost / tot_kwh * 100, 2)
        elif lp_schedule and export_credit_actual is None:
            # LP-optimised non-current plan: bucket each step's export by its
            # explicit free/over-cap kWh split (export_cap_free_kwh /
            # export_cap_over_kwh), same as the import energy_lines above — NOT by
            # the step's blended export_rate. For a daily-capped FiT (e.g. EA
            # BatteryEase: 8c first 10 kWh/day, 3c beyond) the solver reports a
            # per-hour blended rate for whichever hour the day's cap boundary
            # falls in, and that crossover lands in a different hour with a
            # different free/over ratio each day — bucketing by the blended rate
            # fragmented the FiT into a fistful of one-off "Solar Export" lines at
            # rates that match nothing on the retailer's bill. The solver's own
            # per-step credit is exp_free*free_rate + exp_over*over_rate, so
            # bucketing the tranches reconciles to the same total.
            step_tier = self._lp_step_tier_resolver(plan, "export")
            for step in lp_schedule:
                exp = step.get('export_kwh', 0.0)
                free = step.get('export_cap_free_kwh', 0.0)
                over = step.get('export_cap_over_kwh', 0.0)
                if free > 1e-9:
                    key = tier_key(step.get('export_cap_free_rate', 0.0),
                                   step_tier(step, 'export_cap_free_rate'))
                    if key[1] > 0:
                        fit_tier_data[key]['kwh']  += free
                        fit_tier_data[key]['cost'] += free * key[1]
                if over > 1e-9:
                    key = tier_key(step.get('export_cap_over_rate', 0.0),
                                   step_tier(step, 'export_cap_over_rate'))
                    if key[1] > 0:
                        fit_tier_data[key]['kwh']  += over
                        fit_tier_data[key]['cost'] += over * key[1]
                uncapped = exp - free - over
                if uncapped > 1e-6:
                    key = tier_key(step.get('export_rate', 0.0),
                                   step_tier(step, 'export_rate'))
                    if key[1] > 0:
                        fit_tier_data[key]['kwh']  += uncapped
                        fit_tier_data[key]['cost'] += uncapped * key[1]
        else:
            # Current plan with fixed FiT (e.g. Flow Power): apply plan rate to actual export_data.
            #
            # Prefer 5-minute short-term statistics: FiT windows sit on half-hour
            # boundaries (Flow Power 17:30-19:30), and matching an hourly bucket's
            # start timestamp against such a window misattributes up to an hour of
            # export at each edge (real case: 121 kWh of 17:30-18:00 export dropped
            # because the 17:00 bucket "starts" outside the window). 5-minute buckets
            # attribute export to the window it actually occurred in.
            fine = export_fine_data or []
            covered_hours = set()
            for d in fine:
                local_dt = d['timestamp'].astimezone(tz)
                covered_hours.add(local_dt.replace(minute=0, second=0, microsecond=0))
                for rate, part_kwh, tier_label in self._split_capped_kwh(
                        plan, "export", local_dt, d['value'], daily_used,
                        export_cap_labels, actual_days):
                    if rate > 0:
                        key = tier_key(rate, tier_label)
                        fit_tier_data[key]['kwh']  += part_kwh
                        fit_tier_data[key]['cost'] += part_kwh * rate
            # GridLens's own sub-hourly archive (subhourly_energy_archive.py): for a
            # day whose hours aren't (fully) covered by 5-minute data above, splice
            # in its archived reconstruction — real per-30-minute-slot energy, not
            # a pro-rated guess — before falling back to the even-split heuristic
            # below. Unlike the live loop above this works for a day archived
            # under ANY plan (the raw energy isn't rate-bucketed), so it benefits
            # ranking an alternative plan against this household's own history,
            # not just re-pricing whichever plan was actually held that day.
            #
            # Skip only hours the 5-minute data already priced (fine_hours, frozen
            # before this loop) — never hours this loop itself just touched, or the
            # second 30-minute slot of every hour is dropped (same bug as the
            # import side, fixed 2026-12-11).
            if subhourly_archive:
                fine_hours = frozenset(covered_hours)
                for day_iso in subhourly_archive:
                    recs = self._archived_fine_records(day_iso, "export", subhourly_archive, tz)
                    if not recs:
                        continue
                    for d in recs:
                        local_dt = d['timestamp'].astimezone(tz)
                        hour_key = local_dt.replace(minute=0, second=0, microsecond=0)
                        if hour_key in fine_hours:
                            continue
                        covered_hours.add(hour_key)
                        for rate, part_kwh, tier_label in self._split_capped_kwh(
                                plan, "export", local_dt, d['value'], daily_used,
                                export_cap_labels, actual_days):
                            if rate > 0:
                                key = tier_key(rate, tier_label)
                                fit_tier_data[key]['kwh']  += part_kwh
                                fit_tier_data[key]['cost'] += part_kwh * rate

            # Hourly fallback for hours covered by neither 5-minute data nor the
            # archive above: split each bucket across its two half-hours (windows
            # never split finer than :30), assuming export is spread evenly within
            # the bucket. Not cap-aware — only fires for a day with no 5-minute
            # data AND no archive entry (old historical gap predating the archive,
            # or the archive not yet wired for this entry).
            for d in export_data:
                local_dt = d['timestamp'].astimezone(tz)
                if local_dt.replace(minute=0, second=0, microsecond=0) in covered_hours:
                    continue
                # get_export_rate_info, not get_export_rate: the half-hours of
                # one bucket can fall in different tiers, and each half needs
                # its own tier identity or two tiers sharing a rate merge.
                for half_dt in (local_dt, local_dt + timedelta(minutes=30)):
                    info = plan.get_export_rate_info(half_dt)
                    r = info.get('rate') or 0.0
                    if r > 0:
                        key = tier_key(r, info.get('label'))
                        fit_tier_data[key]['kwh']  += d['value'] / 2
                        fit_tier_data[key]['cost'] += d['value'] / 2 * r

        # Label every FiT tier the plan declares (even ones with zero export so
        # far), same precedence as energy_lines: the plan's own flat label first,
        # the cap-split "(first/after N kWh/day)" label wins when it applies.
        # export_cap_labels (this method's local dict) is populated on the
        # current-plan fixed-FiT path (_split_capped_kwh); opt_result's
        # 'export_cap_labels' carries the same free/after-cap labels for the LP
        # path (build_rate_caps, export-direction only — see its docstring for
        # why it's kept separate from the import side) so a capped alt-plan
        # FiT gets "(after N kWh/day)" on its post-cap line instead of a bare
        # "Solar Export".
        fit_rate_to_label: dict = {
            round(float(r['rate']), 4): r.get('label', 'Solar Export')
            for r in plan.get_export_rate_defs() if r.get('rate') is not None
        }
        fit_rate_to_label.update(opt_result.get('export_cap_labels', {}) if opt_result else {})
        fit_rate_to_label.update(export_cap_labels)
        fit_rate_to_label[-1.0] = 'Feed-in (spot price)'

        # FiT lines come from the buckets that actually hold export, same as
        # before tier keying — deliberately NOT seeded with every declared
        # tier the way energy_lines is. A real bill doesn't print a feed-in
        # window you never exported into, and seeding would manufacture a
        # "0.00 c/kWh × 0.0 kWh" row for every plan carrying an explicit 0c
        # "no feed-in" tier (the export bucketing all guards on rate > 0, so
        # such a tier never gets a bucket of its own).
        #
        # AGL Battery Rewards needs no seeding to render its three lines: the
        # morning-peak window carried 0.292 kWh on the bill that exposed this,
        # and tier keying is what stops it merging into the off-peak line.
        fit_all_keys = sorted_tier_keys(fit_tier_data.keys())
        fit_lines = []
        for key in fit_all_keys:
            rk = key[1]
            is_spot_avg = (rk == -1.0 and _spot_fit_avg_c is not None)
            lbl, rng = tier_label_and_range(
                key, export_tier_ranges, export_time_ranges,
                fit_rate_to_label, 'Solar Export')
            fit_lines.append({
                'label': 'Spot feed-in (period average)' if is_spot_avg else lbl,
                'rate_c': (_spot_fit_avg_c if is_spot_avg
                           else (round(rk * 100, 2) if rk >= 0 else None)),
                'kwh': round(fit_tier_data[key]['kwh'], 2),
                'amount': round(fit_tier_data[key]['cost'], 2),
                'time_range': rng if rk >= 0 else None,
            })
        fit_credit = round(sum(l['amount'] for l in fit_lines), 2)
        fit_eligible_kwh = round(sum(l['kwh'] for l in fit_lines), 2)
        fit_rate_c = round(fit_credit / fit_eligible_kwh * 100, 2) if fit_eligible_kwh > 0 else 0.0

        # Demand charge (peak-kW), only when the customer is on a demand tariff and
        # the plan carries one. Uses actual metered usage for the current plan and
        # the LP dispatch (battery peak-shaving) for optimised alternatives.
        demand = self._compute_demand_charge(
            plan, usage_data, opt_result, actual_days, tz,
            prefer_actual=import_cost_actual is not None,
        )
        demand_amount = demand['amount'] if demand else 0.0

        energy_charges = round(sum(line['amount'] for line in energy_lines), 2)
        gross_charges = round(
            energy_charges + supply_amount + subscription_amount + demand_amount + cl_amount, 2)

        # Price Efficiency Adjustment (Flow Power).
        # Use computed PEA from AEMO spot prices when available; no fallback estimate.
        pea_credit = 0.0
        pea_breakdown = None
        if pea_result:
            pea_credit = pea_result['pea_credit']
            pea_breakdown = pea_result

        # VPP participation credit (e.g. EA BatteryEase $15/month, AGL $80/yr, ENGIE $240/yr).
        vpp_daily = getattr(plan, 'fixed_daily_credit', 0.0)
        vpp_credit = round(vpp_daily * actual_days, 2) if vpp_daily else 0.0

        # Conditional day-credits (e.g. GloBird ZEROHERO's $1/day for <=0.03 kWh/hour
        # import, 6-9pm). For the current plan, evaluate against ACTUAL historical
        # import (real behaviour decides what was earned) rather than the LP's
        # hypothetical opt_result — otherwise this total silently omitted the credit
        # entirely, since it's a distinct mechanism from the priced energy_lines above.
        # For alternative/LP-optimised plans, reuse the LP's own earned-day count
        # (already correctly reflected in their ranking cost) so this itemised total
        # matches that ranking instead of double-guessing dispatch that never ran.
        if import_cost_actual is not None:
            conditional_amount, conditional_detail = self._calculate_actual_conditional_credits(
                plan, usage_data, actual_days,
            )
        elif opt_result and opt_result.get('conditional_credits'):
            conditional = opt_result['conditional_credits']
            conditional_amount = round(sum(c.get('amount', 0.0) for c in conditional.values()), 2)
            conditional_detail = {
                label: {
                    'amount': round(c.get('amount', 0.0), 2),
                    'days_earned': c.get('days_earned', 0),
                    'days_total': c.get('days_total', 0),
                    'time_range': credit_time_ranges.get(label),
                }
                for label, c in conditional.items()
            }
        else:
            conditional_amount, conditional_detail = 0.0, {}

        net_total = round(
            gross_charges - fit_credit - pea_credit - vpp_credit - conditional_amount, 2)
        # GST only applies to what's actually purchased from the retailer (energy,
        # supply/subscription/demand/controlled-load charges) — gross_charges. FiT,
        # VPP, PEA and conditional credits are not a taxable supply (the customer
        # isn't selling anything to the retailer in a GST sense), so they're
        # subtracted at face value and must not shrink the GST component.
        gst_included = round(gross_charges / 11, 2)
        # Some retailers print line items / subtotals ex-GST with GST added at the
        # bottom; others fold GST into every line like we do and only show the
        # inc-GST total. Exposing both lets a customer reconcile against either
        # bill layout instead of just the one we compute natively.
        total_ex_gst = round(net_total - gst_included, 2)

        result: dict = {
            'energy_lines': energy_lines,
            'supply': {
                'rate_per_day': round(plan.daily_supply_charge, 4),
                'days': actual_days,
                'amount': supply_amount,
            },
            'subscription': {
                'rate_per_month': subscription_fee,
                'months': round(actual_days / 30.44, 2),
                'amount': subscription_amount,
            } if subscription_amount else None,
            'demand': demand,
            'controlled_load': {'lines': cl_lines, 'amount': cl_amount} if cl_lines else None,
            'fit': {
                'lines': fit_lines,
                'rate_c': fit_rate_c,
                'kwh': fit_eligible_kwh,
                'total_export_kwh': round(total_export_kwh, 2),
                'credit': fit_credit,
            },
            'vpp_credit': round(vpp_credit, 2) if vpp_credit else None,
            'pea_credit': round(pea_credit, 2) if pea_breakdown is not None else None,
            'pea_breakdown': pea_breakdown,
            'conditional_credits': conditional_detail or None,
            'gross_charges': gross_charges,
            'gst_included': gst_included,
            'total_ex_gst': total_ex_gst,
            'total': net_total,
        }

        if is_spot_priced:
            # This plan has no fixed tariff — import and export follow the live
            # wholesale (AEMO) price every 5 minutes. The usage / feed-in lines
            # above are the period totals at the average c/kWh that actually
            # resulted; the "Average hourly price" chart shows how much the rate
            # moved. Not a "battery optimisation saving" note — the whole bill is
            # already spot-priced.
            result['spot_note'] = (
                'Variable-rate plan: import and export track the live wholesale '
                'price. Figures above are period totals at the average rate that '
                'resulted; see the hourly price chart for the range.'
            )
        elif comparison_total is not None and abs(comparison_total - net_total) > 0.50:
            saving = round(net_total - comparison_total, 2)
            if saving > 0:
                result['optimisation_note'] = (
                    f'Battery optimisation saves ${saving:.2f}'
                    f' (optimised total: ${comparison_total:.2f})'
                )

        return result

    def _compute_hourly_day_profile(
        self, usage_data: list[dict], export_data: list[dict]
    ) -> list[dict]:
        """Return average import/export kWh per hour-of-day (0-23) in Sydney timezone."""
        from collections import defaultdict
        tz = local_tz()
        imp_by_h: dict = defaultdict(list)
        exp_by_h: dict = defaultdict(list)
        for d in usage_data:
            imp_by_h[d["timestamp"].astimezone(tz).hour].append(d["value"])
        for d in export_data:
            exp_by_h[d["timestamp"].astimezone(tz).hour].append(d["value"])
        return [
            {
                "hour": h,
                "import_kwh": sum(imp_by_h[h]) / max(len(imp_by_h[h]), 1),
                "export_kwh": sum(exp_by_h[h]) / max(len(exp_by_h[h]), 1),
            }
            for h in range(24)
        ]

    async def _get_avg_price_by_hour(
        self, price_sensor: str, start_time: datetime, end_time: datetime
    ) -> dict:
        """Return {hour: avg_price} from price sensor state history over the period."""
        from collections import defaultdict
        tz = local_tz()
        try:
            from homeassistant.components.recorder import history as recorder_history
            states = await get_instance(self.hass).async_add_executor_job(
                recorder_history.state_changes_during_period,
                self.hass, start_time, end_time, price_sensor,
            )
            if not states or price_sensor not in states:
                return {}
            by_hour: dict = defaultdict(list)
            for state in states[price_sensor]:
                try:
                    val = float(state.state)
                except (ValueError, TypeError):
                    continue
                by_hour[state.last_changed.astimezone(tz).hour].append(val)
            return {h: sum(v) / len(v) for h, v in by_hour.items() if v}
        except Exception as exc:
            _LOGGER.warning("Could not build price-by-hour profile for %s: %s", price_sensor, exc)
            return {}

    def _aggregate_kwh_by_hod(self, data: list[dict]) -> dict:
        """Average kWh by hour-of-day (Sydney time). Returns {0-23: avg_kwh}."""
        from collections import defaultdict
        tz = local_tz()
        by_hod: dict = defaultdict(list)
        for d in data:
            by_hod[d['timestamp'].astimezone(tz).hour].append(d['value'])
        return {h: sum(v) / len(v) for h, v in by_hod.items() if v}

    def _deferrable_min_kw(self, index: int) -> float:
        """Lowest power device ``index`` can physically be given, kW. 0 = no floor.

        Only a modulating load has one: an EV must not be offered below ~6 A (IEC 61851), so
        its feasible set is ``{0} ∪ [min_kw, max_kw]`` rather than ``[0, max_kw]``.

        **Reserved for a later semi-continuous constraint.** The LP still uses a plain
        continuous ``0..max_kw`` variable and ignores this value entirely — enforcing the hole
        in the feasible set would need a MILP binary per device per slot, which is a real
        solve-time cost on a model that currently goes MILP only for conditional credits.
        Today the floor is enforced downstream, in ``control/modulating_controller.py``, which
        has to own the decision anyway (it is the only layer that sees live surplus). This is
        plumbed through now so the constraint can be switched on without re-threading config
        through three modules.

        Uses the *configured* phase count only (0 → 1). The controller can do better — it
        auto-derives phases from the setpoint entity's own max — but that needs a live entity
        read, and understating a floor nothing yet reads is harmless.
        """
        setpoint = (
            self.deferrable_load_setpoint[index]
            if index < len(self.deferrable_load_setpoint) else ""
        )
        if not setpoint:
            return 0.0
        amps = (
            float(self.deferrable_load_min_current[index])
            if index < len(self.deferrable_load_min_current)
            and self.deferrable_load_min_current[index]
            else DEFAULT_MIN_CHARGE_CURRENT_A
        )
        volts = (
            float(self.deferrable_load_voltage[index])
            if index < len(self.deferrable_load_voltage) and self.deferrable_load_voltage[index]
            else DEFAULT_SUPPLY_VOLTAGE
        )
        phases = (
            int(self.deferrable_load_phases[index])
            if index < len(self.deferrable_load_phases) and self.deferrable_load_phases[index]
            else 1
        )
        return max(0.0, amps * volts * phases) / 1000.0

    async def _get_deferrable_data(
        self, start_time: datetime, end_time: datetime, exclude_greedy: bool = False
    ) -> tuple[list[dict], list[dict], list[dict]]:
        """Fetch all deferrable load sensors.

        Returns:
            (combined_list, deferrable_loads, per_sensor_hod_avgs) where:
            - combined_list: summed hourly time series (for base-load subtraction)
            - deferrable_loads: per-device LP parameters with 'sensor_id', 'name',
              'daily_kwh', 'max_kw'
            - per_sensor_hod_avgs: list of {hour: avg_kwh} dicts, one per sensor,
              for per-device chart display on market-linked plan profiles

        exclude_greedy: when True, each device's daily_kwh (below) has its tracked Greedy
            Consumption energy (greedy_energy.py) subtracted first, so the LP isn't asked
            to re-justify — for every ALTERNATIVE plan — demand that only existed because
            the current plan made it momentarily free. combined_list/per_sensor_hod_avgs
            (base-load subtraction, chart display) are deliberately NOT touched: those
            must keep reflecting real physical energy flow. See FEATURES.md §1/§7.
        """
        from collections import defaultdict
        combined: dict = defaultdict(float)
        deferrable_loads: list[dict] = []
        per_sensor_hod_avgs: list[dict] = []
        days = max(1, round((end_time - start_time).total_seconds() / 86400))
        greedy_trackers = self.hass.data.get(DOMAIN, {}).get(
            f"{self.entry.entry_id}_greedy_trackers", {}
        ) if exclude_greedy else {}
        # Same name resolution as sensor.py's _build_deferrable_loads (control switch
        # anchor first, then the Energy Dashboard's per-device label, e.g. "Hot Water")
        # so the power chart's legend/tooltip names match the power-flow card's — a raw
        # friendly_name here would instead surface the underlying sensor's own name
        # (e.g. a Sigenergy smart port) whenever the two diverge.
        dashboard_names = await async_get_energy_dashboard_names(self.hass)

        for i, sensor_id in enumerate(self.deferrable_load_sensors):
            raw = await self._get_usage_data(start_time, end_time, sensor_id)
            if not raw:
                _LOGGER.warning("No statistics data for deferrable sensor %s", sensor_id)
                per_sensor_hod_avgs.append({})
                continue

            divisor = energy_unit_divisor(self.hass, sensor_id)
            if divisor is None:
                _LOGGER.warning(
                    "Cannot determine the unit of deferrable sensor %s (no state, no "
                    "registry unit) — skipping it this refresh rather than guessing kWh",
                    sensor_id,
                )
                per_sensor_hod_avgs.append({})
                continue
            sw = self.deferrable_load_switches[i] if i < len(self.deferrable_load_switches) else ""
            name = resolve_device_name(
                self.hass, sw or None, sensor_id, dashboard_names=dashboard_names
            ) or sensor_id
            if divisor != 1.0:
                _LOGGER.info("Deferrable sensor %s: dividing statistics by %g for kWh", sensor_id, divisor)

            sensor_records: list[dict] = []
            sensor_total = 0.0
            for d in raw:
                kwh = d['value'] / divisor
                combined[d['timestamp']] += kwh
                sensor_total += kwh
                sensor_records.append({'timestamp': d['timestamp'], 'value': kwh})

            per_sensor_hod_avgs.append(self._aggregate_kwh_by_hod(sensor_records))

            max_kw = (
                self.deferrable_load_max_kw[i]
                if i < len(self.deferrable_load_max_kw)
                else 3.5
            )

            # Availability window: the device's stored weekly schedule (7x24
            # per-weekday grid from the dashboard schedule card) when the user has
            # painted one, else unrestricted (any hour) — the schedule card is the
            # only place this is set now (see const.py's note on the retired static
            # deferrable_load_hours config field).
            week = None
            sched_store = self.hass.data.get(DOMAIN, {}).get(
                f"{self.entry.entry_id}_deferrable_schedules"
            )
            if sched_store is not None:
                try:
                    week = await sched_store.async_get(sensor_id)
                except Exception:  # noqa: BLE001 — a broken store must not kill the calc
                    week = None

            greedy_kwh = 0.0
            tracker = greedy_trackers.get(i)
            if tracker is not None and getattr(tracker, "sensor_entity_id", None):
                greedy_raw = await self._get_usage_data(
                    start_time, end_time, tracker.sensor_entity_id
                )
                greedy_kwh = sum(d["value"] for d in greedy_raw) if greedy_raw else 0.0
                if greedy_kwh > 0.0:
                    _LOGGER.info(
                        "Deferrable %s: excluding %.2f kWh of tracked Greedy Consumption "
                        "from its %.2f kWh alternative-plan target",
                        sensor_id, greedy_kwh, sensor_total,
                    )

            # Divide by how much of the window this sensor actually has statistics for,
            # not the nominal window size. A sensor that's just been added (or whose
            # integration reset its lifetime counter) may only have a few real days of
            # "hour" records inside a nominal 14-day (or longer) request — dividing its
            # real total by the full nominal `days` dilutes it with phantom zero-days the
            # sensor was never reporting for, silently understating daily_kwh by up to
            # (nominal days / real days)x. Found 2026-09-12: a Wattpilot re-paired 2 days
            # earlier had exactly 2 days of statistics inside a 14-day advisory window,
            # producing 2.38 kWh/day (33.3 kWh / 14) instead of the ~16.7 kWh/day its
            # actual 2 days of data implied — the LP then correctly-but-uselessly
            # scheduled ~18 minutes of charging for a device that needed hours. Floored at
            # 1.0 day (not the request's `days`) so a sensor with only a few hours of data
            # doesn't get wildly extrapolated into an even less trustworthy daily figure.
            first_ts = min(d['timestamp'] for d in raw)
            covered_days = max(1.0, min(float(days), (end_time - first_ts).total_seconds() / 86400.0))
            if covered_days < days - 1e-6:
                _LOGGER.warning(
                    "Deferrable sensor %s only has %.1f day(s) of statistics inside the "
                    "%d-day window — averaging its %.2f kWh over %.1f day(s), not %d",
                    sensor_id, covered_days, days, sensor_total, covered_days, days,
                )
            daily_kwh = max(0.0, sensor_total - greedy_kwh) / covered_days
            # Run mode / daily run-hours target (run_mode.py). An hours target replaces
            # the kWh history as the baseline — hours × max_kw, which the LP (capped at
            # max_kw × dt per slot) plans as exactly that many full-power hours. Both the
            # live plan and plan comparison read this dict, so they agree. "Always run
            # in schedule" ignores daily_kwh entirely (the painted grid is the energy —
            # see the 'fixed' key where each caller builds its hour_mask).
            from . import run_mode as _rm
            run_store = self.hass.data.get(DOMAIN, {}).get(f"{self.entry.entry_id}_run_modes")
            run_mode = run_store.cached_mode(sensor_id) if run_store else _rm.DEFAULT_MODE
            run_hours = run_store.cached_hours(sensor_id) if run_store else 0.0
            if run_mode != _rm.MODE_ALWAYS and run_hours > 0:
                _LOGGER.info(
                    "Deferrable %s: daily run-hours target %.1f h -> %.2f kWh/day "
                    "(history said %.2f)", sensor_id, run_hours,
                    _rm.hours_target_kwh(run_hours, max_kw), daily_kwh,
                )
                daily_kwh = _rm.hours_target_kwh(run_hours, max_kw)
            if week is not None:
                from .schedule_grid import max_daily_hours
                window_capacity = max_daily_hours(week) * max_kw
            else:
                window_capacity = 24 * max_kw
            if daily_kwh > window_capacity:
                _LOGGER.warning(
                    "Deferrable %s needs %.1f kWh/day but its availability window "
                    "can only deliver %.1f kWh/day — the optimizer will schedule "
                    "the maximum the window allows",
                    sensor_id, daily_kwh, window_capacity,
                )

            deferrable_loads.append({
                'sensor_id': sensor_id,
                'name': name,
                'daily_kwh': daily_kwh,
                'max_kw': max_kw,
                'min_kw': self._deferrable_min_kw(i),
                'week': week,
                'run_mode': run_mode,
                'run_hours': run_hours if run_mode != _rm.MODE_ALWAYS else 0.0,
                'control_entity': sw,
                # Static config only — see soc_initial_percent's docstring in
                # battery_optimizer.optimize_hourly_schedule for why a live reading is
                # never added here (this class's own LP use has no "now").
                'soc_sensor_id': (
                    self.deferrable_load_soc_sensors[i]
                    if i < len(self.deferrable_load_soc_sensors) else ""
                ) or None,
                'soc_max_percent': (
                    self.deferrable_load_soc_max_percent[i]
                    if i < len(self.deferrable_load_soc_max_percent) else 100.0
                ),
                'soc_capacity_kwh': (
                    self.deferrable_load_soc_capacity_kwh[i]
                    if i < len(self.deferrable_load_soc_capacity_kwh) else 0.0
                ),
            })
            _LOGGER.warning(
                "Deferrable sensor %s (%s): %.2f kWh/day, max %.1f kW, hours %s",
                sensor_id, name, daily_kwh, max_kw,
                "weekly schedule" if week is not None else "all",
            )

        combined_list = [
            {'timestamp': ts, 'value': val}
            for ts, val in sorted(combined.items())
        ]
        return combined_list, deferrable_loads, per_sensor_hod_avgs

    def _subtract_ev_from_load(
        self, load_data: list[dict], ev_data: list[dict]
    ) -> list[dict]:
        """Return base load = load - EV charging, clamped to ≥ 0."""
        if not ev_data:
            return load_data
        ev_map = {
            d['timestamp'].replace(minute=0, second=0, microsecond=0): d['value']
            for d in ev_data
        }
        result = []
        for d in load_data:
            ts = d['timestamp'].replace(minute=0, second=0, microsecond=0)
            ev_kwh = ev_map.get(ts, 0.0)
            result.append({'timestamp': d['timestamp'], 'value': max(0.0, d['value'] - ev_kwh)})
        return result

    async def _get_avg_stat_by_hod(
        self, sensor_id: str, start_time: datetime, end_time: datetime, stat: str = "mean"
    ) -> dict:
        """Return {hour: avg_value} using HA long-term statistics (mean/sum/etc).

        Uses the pre-aggregated hourly statistics rather than raw state changes,
        so it is fast even for high-frequency sensors like battery SOC.
        """
        try:
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass, start_time, end_time,
                {sensor_id}, "hour", None, {stat},
            )
            if not stats or sensor_id not in stats:
                return {}
            tz = local_tz()
            from collections import defaultdict
            by_hod: dict = defaultdict(list)
            for rec in stats[sensor_id]:
                val = rec.get(stat)
                if val is None:
                    continue
                ts = rec["start"]
                if isinstance(ts, (int, float)):
                    ts = datetime.fromtimestamp(ts, tz=timezone.utc)
                elif ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                by_hod[ts.astimezone(tz).hour].append(float(val))
            return {h: sum(v) / len(v) for h, v in by_hod.items() if v}
        except Exception as exc:
            _LOGGER.warning("Could not get %s stat for %s: %s", stat, sensor_id, exc)
            return {}

    async def _fetch_5min_prices(
        self, sensor_id: str, start_time: datetime, end_time: datetime
    ) -> list[dict]:
        """Fetch raw 5-minute AEMO price state changes for PEA calculation.

        Returns a list of {timestamp (UTC-aware), value ($/kWh)} records, one per
        state change.  Using raw 5-min samples rather than hourly averages lets
        _compute_pea_credit compute TWAP as the true mean of every dispatch
        interval, and LWAP using the actual per-interval prices within each hour.
        """
        try:
            from homeassistant.components.recorder import history as recorder_history
            states = await get_instance(self.hass).async_add_executor_job(
                recorder_history.state_changes_during_period,
                self.hass, start_time, end_time, sensor_id,
            )
            if not states or sensor_id not in states:
                _LOGGER.warning("No state history for price sensor %s", sensor_id)
                return []
            result = []
            for state in states[sensor_id]:
                try:
                    val = float(state.state)
                except (ValueError, TypeError):
                    continue
                ts = state.last_changed
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                result.append({"timestamp": ts, "value": val})
            _LOGGER.warning(
                "Fetched %d raw 5-min price records for %s", len(result), sensor_id
            )
            return result
        except Exception as exc:
            _LOGGER.warning("Could not fetch 5-min prices for %s: %s", sensor_id, exc)
            return []

    # NEM region -> the AEMO NEM 5-min RRP sensor id the aemo_nem integration
    # exposes. Only NEM regions exist (WA/NT are not in the NEM and have no RRP).
    _AEMO_REGION_SENSOR = {
        "NSW": "sensor.aemo_nem_nsw1_current_5min_period_price",
        "VIC": "sensor.aemo_nem_vic1_current_5min_period_price",
        "QLD": "sensor.aemo_nem_qld1_current_5min_period_price",
        "SA":  "sensor.aemo_nem_sa1_current_5min_period_price",
        "TAS": "sensor.aemo_nem_tas1_current_5min_period_price",
        "NSW1": "sensor.aemo_nem_nsw1_current_5min_period_price",
        "VIC1": "sensor.aemo_nem_vic1_current_5min_period_price",
        "QLD1": "sensor.aemo_nem_qld1_current_5min_period_price",
        "SA1":  "sensor.aemo_nem_sa1_current_5min_period_price",
        "TAS1": "sensor.aemo_nem_tas1_current_5min_period_price",
    }

    def _resolve_aemo_rrp_sensor(self, plan) -> str | None:
        """AEMO 5-min regional reference price sensor for a spot-priced plan.
        Order: the plan's spot_pricing.region -> the household state -> discover
        any aemo_nem 5-min price sensor present. Returns None when the install
        has no such sensor (the plan then falls back to its estimate bands)."""
        region = (plan.spot_pricing or {}).get("region") or self.state or "NSW"
        guess = self._AEMO_REGION_SENSOR.get(str(region).upper())
        if guess and self.hass.states.get(guess) is not None:
            return guess
        # Auto-discovery: any aemo_nem 5-minute price sensor, $/kWh.
        for st in self.hass.states.async_all("sensor"):
            eid = st.entity_id
            if "aemo" in eid and "5min" in eid and "price" in eid:
                if st.attributes.get("unit_of_measurement") in ("$/kWh", "AUD/kWh"):
                    return eid
        return guess if guess is not None else None

    def _spot_retail_rates(self, plan, rrp_5min: list[dict]) -> tuple[dict, dict]:
        """Turn a raw 5-min RRP series into per-clock-hour retail import/export
        rate maps using ``plan.spot_pricing``'s wholesale->retail transform.

        For each 5-min interval:
            retail_import = clamp(rrp * import.multiplier + import.adder,  max=import.cap)
            retail_export = clamp(rrp * export.multiplier + export.adder,  min=export.floor)
        then average the intervals within each clock hour. The per-interval clamp
        (rather than clamping the hour mean) keeps a price-protection cap biting
        on the spike intervals it's meant to, and lets a negative-price interval
        pull the export credit negative — Amber charges to export then.

        Returns ({hour_utc: $/kWh}, {hour_utc: $/kWh}); hours with no RRP sample
        are simply absent, and the caller falls back to the plan's own rates.
        """
        sp = plan.spot_pricing or {}
        imp = sp.get("import") or {}
        exp = sp.get("export") or {}

        def _c(v):  # cents/kWh -> $/kWh, tolerating None
            return None if v is None else float(v) / 100.0

        imp_add = _c(imp.get("adder_c_per_kwh")) or 0.0
        imp_mult = float(imp["multiplier"]) if imp.get("multiplier") is not None else 1.0
        imp_cap = _c(imp.get("cap_c_per_kwh"))
        exp_add = _c(exp.get("adder_c_per_kwh")) or 0.0
        exp_mult = float(exp["multiplier"]) if exp.get("multiplier") is not None else 1.0
        exp_floor = _c(exp.get("floor_c_per_kwh"))

        from collections import defaultdict
        buckets: dict = defaultdict(list)
        for d in rrp_5min:
            h = d["timestamp"].replace(minute=0, second=0, microsecond=0)
            buckets[h].append(d["value"])

        import_by_hour: dict = {}
        export_by_hour: dict = {}
        for h, prices in buckets.items():
            imp_sum = exp_sum = 0.0
            for p in prices:
                ri = p * imp_mult + imp_add
                if imp_cap is not None and ri > imp_cap:
                    ri = imp_cap
                re = p * exp_mult + exp_add
                if exp_floor is not None and re < exp_floor:
                    re = exp_floor
                imp_sum += ri
                exp_sum += re
            n = len(prices)
            import_by_hour[h] = imp_sum / n
            export_by_hour[h] = exp_sum / n
        return import_by_hour, export_by_hour

    @staticmethod
    def _compute_pea_credit(
        usage_data: list[dict],        # [{timestamp (UTC-aware), value (kWh)}]
        price_series_5min: list[dict], # [{timestamp (UTC-aware), value ($/kWh)}] — raw 5-min readings
        bpea: float = 0.017,           # $/kWh benchmark (~1.7c, adjusted annually by Flow Power)
    ) -> dict:
        """Compute Flow Power Price Efficiency Adjustment using raw 5-minute prices.

        Formula (from flowpower.com.au/residential/pricing/our-pricing/pea-calculated/):
          TWAP = mean of every 5-min dispatch price in the billing period
          LWAP = Σ(avg_price_in_hour × import_kwh) / Σ(import_kwh)
          CPEA = LWAP - TWAP
          PEA  = CPEA - BPEA
          credit = -PEA × total_import_kwh  (negative PEA → credit, positive → surcharge)

        Using raw 5-min samples for TWAP avoids averaging-of-averages bias that
        occurs when some hours have fewer than 12 dispatch intervals (data gaps).
        """
        from collections import defaultdict

        # Build hour_utc → [5-min prices] map for LWAP matching.
        hour_prices: dict = defaultdict(list)
        for d in price_series_5min:
            h = d["timestamp"].replace(minute=0, second=0, microsecond=0)
            hour_prices[h].append(d["value"])

        if not hour_prices:
            return None

        # TWAP: simple average of every 5-min price reading in the billing window.
        all_prices = [p for prices in hour_prices.values() for p in prices]
        twap = sum(all_prices) / len(all_prices)

        # LWAP: consumption-weighted average.  Each hour's kWh is weighted by the
        # mean of the actual 5-min prices recorded within that hour.
        total_kwh = 0.0
        weighted_sum = 0.0
        matched = 0
        for rec in usage_data:
            h = rec["timestamp"].replace(minute=0, second=0, microsecond=0)
            kwh = rec["value"]
            prices_in_hour = hour_prices.get(h)
            if not prices_in_hour:
                continue
            avg_hour_price = sum(prices_in_hour) / len(prices_in_hour)
            matched += 1
            total_kwh += kwh
            weighted_sum += avg_hour_price * kwh

        if total_kwh < 0.01 or matched == 0:
            return None

        lwap = weighted_sum / total_kwh
        cpea = lwap - twap              # $/kWh; negative = shifted to cheap hours
        pea  = cpea - bpea             # $/kWh; subtract benchmark
        pea_credit = -pea * total_kwh  # $; positive = credit to customer

        _LOGGER.warning(
            "PEA: LWAP=%.4f TWAP=%.4f CPEA=%.4f BPEA=%.4f PEA=%.4f "
            "credit=$%.2f on %.1f kWh (%d matched hours, %d 5-min intervals)",
            lwap, twap, cpea, bpea, pea, pea_credit, total_kwh, matched, len(all_prices),
        )
        return {
            "lwap_c":        round(lwap  * 100, 3),
            "twap_c":        round(twap  * 100, 3),
            "cpea_c":        round(cpea  * 100, 3),
            "bpea_c":        round(bpea  * 100, 3),
            "pea_c":         round(pea   * 100, 3),
            "total_kwh":     round(total_kwh,   2),
            "pea_credit":    round(pea_credit,  2),
            "matched_hours": matched,
        }

    def _aggregate_battery_by_hod(self, battery_data: list[dict]) -> dict:
        """Average battery charge/discharge by hour-of-day (Sydney time).

        Returns {hour_of_day: {'charge_kwh': float, 'discharge_kwh': float}}.
        """
        from collections import defaultdict
        tz = local_tz()
        sums: dict = defaultdict(lambda: {'charge_kwh': 0.0, 'discharge_kwh': 0.0, 'count': 0})
        for d in battery_data:
            hod = d['timestamp'].astimezone(tz).hour
            sums[hod]['charge_kwh'] += d['charge_kwh']
            sums[hod]['discharge_kwh'] += d['discharge_kwh']
            sums[hod]['count'] += 1
        return {
            h: {
                'charge_kwh':    v['charge_kwh']    / v['count'],
                'discharge_kwh': v['discharge_kwh'] / v['count'],
            }
            for h, v in sums.items()
        }

    def _compute_true_load_data(
        self,
        solar_data: list[dict],
        grid_import_data: list[dict],
        grid_export_data: list[dict],
        battery_data: list[dict],
    ) -> list[dict]:
        """Reconstruct true household load from energy balance.

        true_load = solar + grid_import - grid_export + battery_discharge - battery_charge

        Grid-to-battery charging inflates grid_import without increasing household
        demand; this formula cancels it out so the LP for alternative plans models
        actual appliance demand rather than HEMS-driven grid charging.

        Falls back to grid_import_data when battery data is unavailable.
        """
        if not battery_data:
            return grid_import_data

        solar_map = {
            d['timestamp'].replace(minute=0, second=0, microsecond=0): d['value']
            for d in solar_data
        }
        export_map = {
            d['timestamp'].replace(minute=0, second=0, microsecond=0): d['value']
            for d in grid_export_data
        }
        battery_map = {
            d['timestamp'].replace(minute=0, second=0, microsecond=0): d
            for d in battery_data
        }

        result = []
        for d in grid_import_data:
            ts = d['timestamp'].replace(minute=0, second=0, microsecond=0)
            solar_kwh  = solar_map.get(ts, 0.0)
            export_kwh = export_map.get(ts, 0.0)
            batt       = battery_map.get(ts, {})
            discharge  = batt.get('discharge_kwh', 0.0)
            charge     = batt.get('charge_kwh', 0.0)
            true_load  = solar_kwh + d['value'] - export_kwh + discharge - charge
            result.append({'timestamp': d['timestamp'], 'value': max(0.0, true_load)})
        return result

    def _build_plan_hourly_profile(
        self,
        day_profile: list[dict],
        plan,
        avg_import_prices: dict,
        avg_export_prices: dict,
        start_date: datetime,
    ) -> list[dict]:
        """Apply plan rates to the hourly day profile, returning per-hour cost/income."""
        tz = local_tz()
        # Use mid-period date for DST-aware rate lookup
        sample_date = start_date + timedelta(days=15)
        result = []
        for slot in day_profile:
            h = slot["hour"]
            dt = datetime(sample_date.year, sample_date.month, sample_date.day, h, 0, tzinfo=tz)
            if plan.is_market_linked and avg_import_prices:
                imp_rate = avg_import_prices.get(h, 0.15)
                # Fall back to plan.get_export_rate (time-aware) rather than the flat
                # feed_in_tariff=0 so hours where the price sensor has no state change
                # (e.g. Flow Power's FiT sensor only fires at 17:30 and 19:30) still
                # get the correct rate instead of zero.
                plan_exp_rate = plan.get_export_rate(dt)
                exp_rate = avg_export_prices.get(h, plan_exp_rate) if avg_export_prices else plan_exp_rate
            else:
                imp_rate = plan.get_import_rate(dt)
                exp_rate = plan.get_export_rate(dt)
            result.append({
                "hour": h,
                "import_kwh": round(slot["import_kwh"], 4),
                "export_kwh": round(slot["export_kwh"], 4),
                "import_cost": round(slot["import_kwh"] * imp_rate, 4),
                "export_income": round(slot["export_kwh"] * exp_rate, 4),
                "import_rate": round(imp_rate, 4),
                "export_rate": round(exp_rate, 4),
            })
        return result

    @staticmethod
    def _history_entry_dt(date_str: str, tz) -> datetime:
        """Parse a plan-history entry's bare 'YYYY-MM-DD' into local midnight."""
        y, m, d = (int(x) for x in date_str[:10].split('-'))
        return datetime(y, m, d, tzinfo=tz)

    def _plan_history_segments(
        self, entries: list[dict], start_date: datetime, end_date: datetime,
    ) -> list[tuple[str, datetime, datetime]]:
        """Split [start_date, end_date) into (plan_name, seg_start, seg_end) runs
        wherever a plan-history entry falls strictly inside the window.

        This generalises the old single "plan active at start_date" lookup
        (formerly __init__.py's _plan_from_history, since removed) to handle a switch that happens
        *during* the comparison window rather than picking one plan for the
        whole range: a household that switched plans mid-window was genuinely
        on two different tariffs, and each side of the switch should be priced
        against its own real usage — not have the whole window silently
        misattributed to whichever plan the window's start date happens to land
        on either side of (see docs/GRIDLENS_CHECKLIST.md 2026-09-15).

        Returns [] if no entry qualifies for any part of the window (unknown
        plan) — same "leave current_plan_override alone" contract the old
        function had. Returns a single segment spanning the whole window when
        there's no switch inside it, so callers can special-case len() <= 1
        as "business as usual".
        """
        if not entries:
            return []
        tz = getattr(start_date, 'tzinfo', None) or timezone.utc
        dated = sorted(
            ((self._history_entry_dt(e['date'], tz), e['plan_name']) for e in entries),
            key=lambda t: t[0],
        )
        # Switch points strictly inside the window split it into segments.
        boundaries = sorted({start_date, end_date} | {
            dt for dt, _ in dated if start_date < dt < end_date
        })
        segments = []
        for seg_start, seg_end in zip(boundaries, boundaries[1:]):
            if seg_end <= seg_start:
                continue
            active = None
            for dt, plan_name in dated:
                if dt <= seg_start:
                    active = plan_name
            if active:
                segments.append((active, seg_start, seg_end))
        return segments

    def _detect_current_plan(self, days: int) -> tuple:
        """Return (supply_charge, plan_key) for the current plan."""
        plans = self._get_plans()

        # User-configured plan takes priority over auto-detection.
        # current_plan_override may be a slug ID or a "Retailer - Plan Name" string.
        duplicates = self._duplicate_plan_keys()
        if self.current_plan_override:
            for plan in plans:
                plan_key = self._plan_key(plan, duplicates)
                if plan_key == self.current_plan_override or getattr(plan, 'plan_id', None) == self.current_plan_override:
                    supply = plan.daily_supply_charge * days
                    _LOGGER.info("Current plan (configured): %s (supply $%.2f)", plan_key, supply)
                    return supply, plan_key

        # Fall back to guessing from the price sensor entity name.
        if not self.import_price_sensor:
            return 25.00, None

        sensor = self.import_price_sensor.lower()
        for plan in plans:
            retailer_slug = plan.retailer.lower().replace(" ", "_")
            if retailer_slug in sensor or plan.retailer.lower().split()[0] in sensor:
                supply = plan.daily_supply_charge * days
                plan_key = self._plan_key(plan, duplicates)
                _LOGGER.info("Current plan (auto-detected): %s (supply $%.2f)", plan_key, supply)
                return supply, plan_key

        return 25.00, None  # Fallback

    async def _get_usage_data(
        self, start_time: datetime, end_time: datetime, sensor_id: str = None,
        period: str = "hour",
    ) -> list[dict]:
        """Get historical usage data from HA statistics (change values per period).

        period="hour" reads long-term statistics; period="5minute" reads short-term
        statistics, which only exist within the recorder's retention window — callers
        using 5minute must tolerate partial or empty coverage.

        This is the single seam every energy series in a comparison comes
        through — see `self._usage_source` in __init__ for what that is for.
        """
        sensor = sensor_id or self.energy_sensor
        if not sensor:
            return []

        if self._usage_source is not None:
            return await self._usage_source.series(
                start_time, end_time, sensor, period
            )

        try:
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass,
                start_time,
                end_time,
                {sensor},
                period,
                None,
                {"change"},
            )

            if not stats or sensor not in stats:
                if period == "hour":
                    _LOGGER.warning(f"No long-term statistics for {sensor}")
                else:
                    _LOGGER.info(f"No {period} short-term statistics for {sensor}")
                return []

            usage_data = []
            for record in stats[sensor]:
                change = record.get("change")
                if change is None:
                    continue
                kwh = max(0.0, float(change))
                ts = record["start"]
                if isinstance(ts, (int, float)):
                    ts = datetime.fromtimestamp(ts, tz=timezone.utc)
                elif ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                usage_data.append({
                    "timestamp": ts,
                    "hour": ts.hour,
                    "value": kwh,
                    "hourly_rate": kwh,
                })

            total = sum(d["value"] for d in usage_data)
            _LOGGER.info(f"Statistics: {len(usage_data)} hourly records for {sensor}, total {total:.2f} kWh")
            return usage_data

        except Exception as e:
            _LOGGER.error(f"Error fetching statistics for {sensor}: {e}", exc_info=True)
            return []

    def _calculate_grid_import(
        self, load_data: list[dict], solar_data: list[dict]
    ) -> tuple[list[dict], list[dict]]:
        """Calculate grid import and export by comparing solar with load.
        
        Grid Import = Total Load - Solar Production (when load > solar)
        Grid Export = Solar Production - Total Load (when solar > load)
        
        Returns: (grid_import_data, grid_export_data)
        
        Note: This is approximate as timestamps may not align perfectly.
        """
        # Create a dict of solar production by timestamp (rounded to nearest hour)
        solar_by_hour = {}
        for solar in solar_data:
            # Round timestamp to nearest hour for matching
            hour_key = solar["timestamp"].replace(minute=0, second=0, microsecond=0)
            if hour_key not in solar_by_hour:
                solar_by_hour[hour_key] = 0
            solar_by_hour[hour_key] += solar["value"]
        
        # Calculate import/export for each period
        grid_import_data = []
        grid_export_data = []
        
        for load in load_data:
            hour_key = load["timestamp"].replace(minute=0, second=0, microsecond=0)
            solar_kwh = solar_by_hour.get(hour_key, 0)
            
            if solar_kwh > load["value"]:
                # Exporting to grid
                export_kwh = solar_kwh - load["value"]
                grid_export_data.append({
                    "timestamp": load["timestamp"],
                    "hour": load["hour"],
                    "value": export_kwh,
                    "hourly_rate": load.get("hourly_rate", 0),
                })
            elif load["value"] > solar_kwh:
                # Importing from grid
                import_kwh = load["value"] - solar_kwh
                grid_import_data.append({
                    "timestamp": load["timestamp"],
                    "hour": load["hour"],
                    "value": import_kwh,
                    "hourly_rate": load.get("hourly_rate", 0),
                })
        
        total_load = sum(d["value"] for d in load_data)
        total_solar = sum(solar_by_hour.values())
        total_import = sum(d["value"] for d in grid_import_data)
        total_export = sum(d["value"] for d in grid_export_data)
        
        _LOGGER.info(f"Grid flow calculation: {total_load:.2f} kWh load, {total_solar:.2f} kWh solar → {total_import:.2f} kWh import, {total_export:.2f} kWh export")
        
        return grid_import_data, grid_export_data

    async def _get_battery_behavior(
        self, start_time: datetime, end_time: datetime
    ) -> List[dict]:
        """Get actual battery charge/discharge behavior from signed power sensor.
        
        Args:
            start_time: Start of period
            end_time: End of period
            
        Returns:
            List of dicts with hourly battery behavior:
            {
                'timestamp': datetime,
                'hour': int (0-23),
                'charge_kwh': float (positive),
                'discharge_kwh': float (positive),
            }
        """
        if not self.battery_power_sensor:
            _LOGGER.warning("No battery power sensor configured")
            return []

        _unit_divisor = lambda eid: power_unit_divisor(self.hass, eid)  # noqa: E731

        charge_divisor = _unit_divisor(self.battery_power_sensor)
        discharge_sensor = self.entry.data.get("battery_discharge_power_sensor")
        discharge_divisor = _unit_divisor(discharge_sensor) if discharge_sensor else 1.0

        _LOGGER.warning(
            "Battery sensors: charge=%s (÷%.0f), discharge=%s (÷%.0f)",
            self.battery_power_sensor, charge_divisor,
            discharge_sensor or "none", discharge_divisor,
        )

        try:
            from homeassistant.components.recorder import history as recorder_history

            sensors_to_fetch = [self.battery_power_sensor]
            if discharge_sensor:
                sensors_to_fetch.append(discharge_sensor)

            all_states = {}
            for sensor_id in sensors_to_fetch:
                fetched = await get_instance(self.hass).async_add_executor_job(
                    recorder_history.state_changes_during_period,
                    self.hass,
                    start_time,
                    end_time,
                    sensor_id,
                )
                if fetched and sensor_id in fetched:
                    all_states[sensor_id] = fetched[sensor_id]

            if not all_states:
                _LOGGER.warning("No historical data for battery sensors")
                return []

            hourly_data: dict = {}

            def _integrate_states(sensor_id: str, divisor: float, sign: float = 1.0) -> None:
                """Integrate power states into hourly_data. sign=1 for charge, -1 for discharge."""
                sensor_states = all_states.get(sensor_id, [])
                prev_ts = prev_pw = None
                for state in sensor_states:
                    try:
                        power_kw = float(state.state) / divisor
                        ts = state.last_changed
                        if prev_ts is not None and prev_pw is not None:
                            dt_h = (ts - prev_ts).total_seconds() / 3600
                            if 0 < dt_h < 1:
                                energy_kwh = prev_pw * dt_h * sign
                                hk = prev_ts.replace(minute=0, second=0, microsecond=0)
                                if hk not in hourly_data:
                                    hourly_data[hk] = {
                                        'timestamp': hk, 'hour': hk.hour,
                                        'charge_kwh': 0.0, 'discharge_kwh': 0.0,
                                    }
                                if energy_kwh > 0:
                                    hourly_data[hk]['charge_kwh'] += energy_kwh
                                else:
                                    hourly_data[hk]['discharge_kwh'] += abs(energy_kwh)
                        prev_ts, prev_pw = ts, power_kw
                    except (ValueError, TypeError):
                        continue

            if discharge_sensor:
                # Two separate unipolar sensors (charge-only + discharge-only, both positive)
                _integrate_states(self.battery_power_sensor, charge_divisor, sign=1.0)
                _integrate_states(discharge_sensor, discharge_divisor, sign=-1.0)
            else:
                # Single signed sensor (positive = charging, negative = discharging)
                _integrate_states(self.battery_power_sensor, charge_divisor, sign=1.0)

            battery_data = sorted(hourly_data.values(), key=lambda x: x['timestamp'])

            total_charge    = sum(d['charge_kwh']    for d in battery_data)
            total_discharge = sum(d['discharge_kwh'] for d in battery_data)
            _LOGGER.warning(
                "Battery behavior: %d hours, %.1f kWh charged, %.1f kWh discharged",
                len(battery_data), total_charge, total_discharge,
            )

            return battery_data
            
        except Exception as e:
            _LOGGER.error(f"Error fetching battery behavior: {e}")
            return []

    async def _calculate_current_plan_cost(self, usage_data: list[dict], export_data: list[dict]) -> float:
        """Calculate the current plan's actual cost from usage and price data.

        Cost = (Import kWh × Purchase Price) - (Export kWh × Feed-in Price)

        Note: Can be NEGATIVE if export credits exceed import costs!
        """
        import_kwh = sum(d["value"] for d in usage_data) if usage_data else 0
        export_kwh = sum(d["value"] for d in export_data) if export_data else 0

        _LOGGER.warning(f"Current plan calculation: import_kwh={import_kwh:.2f}, export_kwh={export_kwh:.2f}")
        _LOGGER.warning(f"Has price sensor: {bool(self.import_price_sensor)}, Has feedin sensor: {bool(self.export_price_sensor)}")

        if not self.import_price_sensor:
            # Estimate without price sensor
            import_cost = import_kwh * 0.15  # ~15c/kWh average
            export_credit = export_kwh * 0.05  # ~5c/kWh average feed-in
            net_cost = import_cost - export_credit
            _LOGGER.warning(f"Current plan cost (estimated): ${import_cost:.2f} import - ${export_credit:.2f} export = ${net_cost:.2f}")
            return net_cost  # Can be negative!

        # Use ACTUAL prices from the configured price sensors
        import_cost = await self._calculate_cost_with_prices(
            usage_data,
            self.import_price_sensor,
            "import"
        )

        export_credit = 0
        if self.export_price_sensor and export_data:
            export_credit = await self._calculate_cost_with_prices(
                export_data,
                self.export_price_sensor,
                "export"
            )

        net_cost = import_cost - export_credit
        _LOGGER.warning(f"Current plan cost (ACTUAL prices): ${import_cost:.2f} import - ${export_credit:.2f} export = ${net_cost:.2f}")

        return net_cost  # Can be negative - you made money!

    async def _calculate_cost_with_prices(
        self,
        usage_data: list[dict],
        price_sensor: str,
        flow_type: str = "import"
    ) -> float:
        """Calculate cost using actual price data from sensor.
        
        Args:
            usage_data: List of usage data with timestamps and values
            price_sensor: Entity ID of price sensor
            flow_type: "import" or "export"
            
        Returns:
            Total cost for the period
        """
        if not usage_data:
            return 0.0
        
        # Get price history for the same period
        start_time = min(d["timestamp"] for d in usage_data)
        end_time = max(d["timestamp"] for d in usage_data)
        
        try:
            from homeassistant.components.recorder import history as recorder_history
            price_states = await get_instance(self.hass).async_add_executor_job(
                recorder_history.state_changes_during_period,
                self.hass,
                start_time,
                end_time,
                price_sensor,
            )
            
            if not price_states or price_sensor not in price_states:
                _LOGGER.warning(f"No price history for {price_sensor} - using estimates")
                avg_price = 0.15 if flow_type == "import" else 0.05
                total_kwh = sum(d["value"] for d in usage_data)
                return total_kwh * avg_price
            
            # Build price lookup by timestamp
            price_by_time = {}
            for state in price_states[price_sensor]:
                try:
                    price = float(state.state)
                    timestamp = state.last_changed
                    # Round to hour for matching
                    hour_key = timestamp.replace(minute=0, second=0, microsecond=0)
                    price_by_time[hour_key] = price
                except (ValueError, TypeError):
                    continue
            
            # Calculate cost by matching usage to prices
            total_cost = 0.0
            matched_kwh = 0
            unmatched_kwh = 0
            
            for usage in usage_data:
                kwh = usage["value"]
                timestamp = usage["timestamp"]
                hour_key = timestamp.replace(minute=0, second=0, microsecond=0)
                
                # Try to find price for this hour
                price = price_by_time.get(hour_key)
                
                if price is not None:
                    # Price sensor reports in $/kWh (e.g. 0.33 = 33c/kWh)
                    total_cost += kwh * price
                    matched_kwh += kwh
                else:
                    # Use average price for unmatched hours (already in $/kWh)
                    avg_price = sum(price_by_time.values()) / len(price_by_time) if price_by_time else (0.15 if flow_type == "import" else 0.05)
                    total_cost += kwh * avg_price
                    unmatched_kwh += kwh
            
            _LOGGER.info(
                f"Calculated {flow_type} cost: ${total_cost:.2f} "
                f"(matched: {matched_kwh:.1f}kWh, estimated: {unmatched_kwh:.1f}kWh)"
            )
            
            return total_cost
            
        except Exception as e:
            _LOGGER.error(f"Error calculating cost with prices: {e}")
            # Fallback to estimates
            avg_price = 0.15 if flow_type == "import" else 0.05
            total_kwh = sum(d["value"] for d in usage_data)
            return total_kwh * avg_price

    async def _calculate_current_plan_cost_with_battery(
        self,
        usage_data: list[dict],
        export_data: list[dict],
        solar_data: list[dict],
        start_time: datetime,
        end_time: datetime,
        battery_data: list[dict] | None = None,
    ) -> float:
        """Calculate the current plan's cost accounting for actual battery behavior.

        If battery is configured:
        - Reads actual battery charge/discharge from sensors
        - This represents what you ACTUALLY did (via EMHASS or other system)
        - Calculates costs based on actual behavior

        If no battery:
        - Falls back to standard calculation

        Args:
            battery_data: pre-fetched battery behavior, when the caller already
                fetched it, to avoid re-running the expensive raw-history query.
        """
        if not self.has_battery or not self.battery_power_sensor:
            # No battery - use standard calculation
            return await self._calculate_current_plan_cost(usage_data, export_data)

        # Get actual battery behavior (fetch only if the caller didn't already)
        if battery_data is None:
            battery_data = await self._get_battery_behavior(start_time, end_time)

        if not battery_data:
            _LOGGER.warning("No battery behavior data - using standard calculation")
            return await self._calculate_current_plan_cost(usage_data, export_data)

        # With battery, we need to account for what was actually imported/exported
        # Battery data shows charge/discharge, which affects grid import/export
        import_kwh = sum(d["value"] for d in usage_data) if usage_data else 0
        export_kwh = sum(d["value"] for d in export_data) if export_data else 0

        # Log actual battery usage
        total_charge = sum(d['charge_kwh'] for d in battery_data)
        total_discharge = sum(d['discharge_kwh'] for d in battery_data)

        _LOGGER.warning(
            f"Current plan with ACTUAL battery: import={import_kwh:.1f}kWh, export={export_kwh:.1f}kWh, "
            f"battery_charge={total_charge:.1f}kWh, battery_discharge={total_discharge:.1f}kWh"
        )

        # Calculate costs using standard method (which already accounts for import/export)
        return await self._calculate_current_plan_cost(usage_data, export_data)

    async def _calculate_plan_cost_with_battery_optimization(
        self,
        plan: RetailerPlan,
        solar_data: list[dict],
        load_data: list[dict],
        export_data: list[dict],
        deferrable_loads: list[dict] = None,
        spot_series: "tuple[dict, dict] | None" = None,
    ) -> Tuple[float, Dict]:
        """Calculate plan cost with OPTIMIZED battery usage.

        This shows what the cost WOULD BE if you optimally used your battery
        for this particular plan's rate structure.

        ``spot_series`` — for a market-linked plan, ``(import_by_hour,
        export_by_hour)`` maps ({hour_utc: $/kWh}) built from the real AEMO RRP
        series by ``_spot_retail_rates``. When given, the LP prices each hour
        from these instead of the plan's static ``get_import_rate`` /
        ``get_export_rate`` bands (an hour missing from the map — pre-history or
        a data gap — still falls back to the band). This is what lets the
        optimiser see negative-price troughs and evening spikes.

        Returns:
            Tuple of (total_cost, optimization_result)
        """
        if not self.battery_optimizer:
            _LOGGER.warning("No battery optimizer - falling back to standard calculation")
            return self._calculate_plan_cost_simple(load_data, plan, spot_series=spot_series), {}

        # Use historical grid_import as load and solar as generation.
        # This answers: "given the same net grid exchange pattern, what is the optimal
        # battery dispatch under each plan?"  The LP then decides WHEN to import/export
        # rather than trying to re-derive the full household consumption (which is
        # entangled with the existing battery behaviour under the current plan).

        # Build load profile first — it spans the full window including nighttime.
        hourly_load = self._build_hourly_profile(load_data)

        # Build solar aligned to load's timestamp range, defaulting to 0 for missing
        # hours (nighttime). Solar statistics have no records during dark hours, so a
        # naive min(len(solar), len(load)) would truncate the LP to daytime only,
        # preventing the optimizer from scheduling any loads to overnight windows.
        load_hour_keys = sorted(set(
            d['timestamp'].replace(minute=0, second=0, microsecond=0)
            for d in load_data
        ))
        solar_by_hour: dict = {}
        for d in solar_data:
            hk = d['timestamp'].replace(minute=0, second=0, microsecond=0)
            solar_by_hour[hk] = solar_by_hour.get(hk, 0.0) + d['value']
        hourly_solar = [solar_by_hour.get(hk, 0.0) for hk in load_hour_keys]

        T = min(len(hourly_solar), len(hourly_load))
        hourly_solar = hourly_solar[:T]
        hourly_load  = hourly_load[:T]

        _LOGGER.warning(
            "Built profiles: solar=%d h (%.1f kWh), grid_import=%d h (%.1f kWh)",
            len(hourly_solar), sum(hourly_solar),
            len(hourly_load),  sum(hourly_load),
        )

        # Derive start_time from load data so the rate array covers the full window.
        if load_data:
            start_time = min(d['timestamp'] for d in load_data)
        elif solar_data:
            start_time = min(d['timestamp'] for d in solar_data)
        else:
            start_time = datetime.now(timezone.utc) - timedelta(days=2)

        tz = local_tz()

        # Demand-charge peak-shaving inputs. Build a per-LP-hour window mask so
        # the optimiser lowers the peak grid import inside the metered window.
        # A plan carrying `demand_periods` stipulates its own demand charge, so
        # it's fed to the LP regardless of `has_demand_tariff` (same reasoning as
        # _compute_demand_charge — that toggle gates only the legacy
        # network-level charge below).
        demand_rate = 0.0
        demand_predicate = None
        demand_days_in_season = 0.0
        _demand_periods = getattr(plan, 'demand_periods', None) or []
        if getattr(plan, 'demand_charge_active', False):
            if _demand_periods:
                # Per-season demand charge: in-window iff SOME period covers this
                # slot's date+time+day-type. The LP still solves a single peak
                # var, so it's priced at a day-weighted blended rate over the
                # seasons the horizon touches (exact per-season peak vars are a
                # later refinement — see OPEN_ITEMS). `_rate_at` gives the
                # covering period's rate for the blend.
                _covers = getattr(plan, 'demand_period_covers', None)
                _rate_at = getattr(plan, 'demand_rate_at', None)

                def demand_predicate(local_dt, _c=_covers, _p=_demand_periods):
                    return bool(_c) and any(_c(pd, local_dt) for pd in _p)
            elif self.has_demand_tariff and getattr(plan, 'demand_charge_per_kw_per_day', 0.0) > 0:
                demand_rate = plan.demand_charge_per_kw_per_day
                window = getattr(plan, 'demand_window', None) or {}
                whours = window.get('hours', DEFAULT_DEMAND_WINDOW_HOURS)
                day_ok = _demand_days_predicate(window.get('days'), getattr(plan, 'plan_id', None))

                def demand_predicate(local_dt):
                    h_ok = True if whours == 'all' else (local_dt.hour in whours)
                    return h_ok and day_ok(local_dt.weekday())

        hourly_import_rates = []
        hourly_export_rates = []
        local_hods = []  # local hour-of-day per LP hour, for availability masks
        demand_window_mask = [] if demand_predicate else None
        local_dows: list[int] = []  # weekday per LP hour (0=Mon), for weekly schedules
        # Full local datetime per LP hour. local_hods/local_dows alone can't
        # resolve which TARIFF TIER an hour fell in for a plan with seasonal
        # rate windows (season_start/season_end are MM-DD), and the bill
        # breakdown needs that to label a tier whose rate another tier shares.
        local_dts: list = []
        _dp_rate_sum, _dp_rate_n = 0.0, 0          # for the blended per-season rate
        _dp_inseason_dates: set = set()            # distinct in-season local dates
        _spot_imp, _spot_exp = spot_series if spot_series else (None, None)
        for hour_idx in range(T):
            local_dt = (start_time + timedelta(hours=hour_idx)).astimezone(tz)
            if _spot_imp is not None:
                _hk = (start_time + timedelta(hours=hour_idx)).astimezone(timezone.utc).replace(
                    minute=0, second=0, microsecond=0)
                # Spot (AEMO RRP-derived) rates are continuously variable, not
                # window-based, so no blending applies there; only the fallback
                # for a gap in the spot series needs it.
                hourly_import_rates.append(
                    _spot_imp[_hk] if _hk in _spot_imp
                    else blended_hour_rate(plan.get_import_rate, local_dt))
                hourly_export_rates.append(
                    _spot_exp[_hk] if _hk in _spot_exp
                    else blended_hour_rate(plan.get_export_rate, local_dt))
            else:
                hourly_import_rates.append(blended_hour_rate(plan.get_import_rate, local_dt))
                hourly_export_rates.append(blended_hour_rate(plan.get_export_rate, local_dt))
            local_hods.append(local_dt.hour)
            local_dows.append(local_dt.weekday())
            local_dts.append(local_dt)
            if demand_predicate:
                in_win = demand_predicate(local_dt)
                demand_window_mask.append(1 if in_win else 0)
                if _demand_periods and in_win:
                    _dp_inseason_dates.add(local_dt.date())
                    if _rate_at:
                        r = _rate_at(local_dt)
                        if r:
                            _dp_rate_sum += r
                            _dp_rate_n += 1
        if _demand_periods and demand_predicate:
            demand_rate = (_dp_rate_sum / _dp_rate_n) if _dp_rate_n else 0.0
            demand_days_in_season = float(len(_dp_inseason_dates))

        # Capped rate windows (e.g. GloBird ZEROHERO's 50 kWh/day free-import window,
        # or a capped Super Export credit) — without this the LP would treat the free
        # tier as unlimited and dump/pull arbitrary kWh through it.
        import_caps, export_caps, import_cap_labels, export_cap_labels = build_rate_caps(
            plan, start_time, T)
        # Conditional day-credits (e.g. GloBird ZEROHERO's "$1/day when imports
        # are 0.03 kWh/hour or less, 6pm-9pm") — without this the comparison
        # would understate a plan carrying one by up to its full annual value,
        # since it's a distinct mechanism from build_rate_caps's continuous
        # price tranches. A no-op ([]) for a plan without one.
        conditional_credits = build_conditional_credits(plan, start_time, T)
        # Real calendar-day boundaries for the LP's per-device daily-total constraint —
        # mirrors advisory/planner.py's live-control path so a plan shown in "compare
        # plans" can't silently disagree with what live control would actually do for
        # the same inputs. See battery_optimizer.py's slot_day_index docstring.
        slot_day_index = slot_calendar_day_index(start_time, T)

        # Translate each device's stored weekly schedule (per-weekday half-hour grid,
        # painted on the dashboard schedule card) into a per-LP-hour mask so the
        # optimizer only schedules it when it is actually available (e.g. an EV that
        # is plugged in overnight cannot soak up midday solar). At this LP's hourly
        # resolution a half-allowed hour becomes a fractional mask (0.5), capping the
        # device at half its hourly energy. No stored schedule = no mask = unrestricted.
        from .schedule_grid import hour_fraction
        lp_deferrable_loads = []
        for dev in (deferrable_loads or []):
            week = dev.get('week')
            lp_dev = dict(dev)
            lp_dev['hour_mask'] = (
                [hour_fraction(week, local_dows[t], local_hods[t]) for t in range(T)]
                if week is not None else None
            )
            # "Always run in schedule": the painted grid is must-run, so no alternative
            # plan may shift it — it costs whatever those fixed hours cost on that plan.
            lp_dev['fixed'] = dev.get('run_mode') == 'always' and week is not None
            lp_deferrable_loads.append(lp_dev)

        # Run LP optimiser in a thread pool so the event loop stays responsive.
        import functools
        result = await self.hass.async_add_executor_job(
            functools.partial(
                self.battery_optimizer.optimize_hourly_schedule,
                solar_profile=hourly_solar,
                load_profile=hourly_load,
                import_rates=hourly_import_rates,
                export_rates=hourly_export_rates,
                deferrable_loads=lp_deferrable_loads,
                demand_rate=demand_rate,
                demand_window_mask=demand_window_mask,
                # Per-season plans: price the shaved peak over the in-season days
                # the horizon actually covers, not every horizon day (a demand
                # charge that only applies ~5 months/yr would otherwise be
                # over-valued ~2.4x on a full-year comparison solve). 0.0 keeps
                # the LP's default (n_days) for the legacy single-window path.
                demand_days_remaining=demand_days_in_season,
                import_caps=import_caps,
                export_caps=export_caps,
                conditional_credits=conditional_credits,
                min_export_price=self._get_min_export_price(),
                slot_day_index=slot_day_index,
                # A fixed historical window, not a rolling horizon: a partial final day
                # (any window ending today) must still be held to its prorated target.
                relax_truncated_day=False,
            )
        )
        # Carried through to _compute_bill_items so capped-rate tiers in the cost
        # breakdown get a real label (e.g. "Free Window... (over cap)") instead of
        # falling into the generic "Energy" bucket. Kept as two direction-scoped
        # dicts (see build_rate_caps) so an export label like "Happy Hour FiT
        # (first N kWh/day)" can't leak into the import energy_lines mapping and
        # reappear there as a phantom zero-kWh line.
        result['import_cap_labels'] = import_cap_labels
        result['export_cap_labels'] = export_cap_labels
        _LOGGER.warning(
            "Optimiser solver=%s  import=%.1f kWh ($%.2f)  export=%.1f kWh ($%.2f)  net=$%.2f",
            result.get('solver', '?'),
            result['total_import_kwh'], result['total_import_cost'],
            result['total_export_kwh'], result['total_export_credit'],
            result['net_cost'],
        )

        # The idealised LP schedule above assumes every scheduled kWh is actually
        # drawn/sold. control/executor.py's live materiality filter refuses to command
        # a real grid force-charge or forced export below a threshold share of the
        # slot — see dispatch_realism.py. Apply the same filter here so a plan's
        # projected cost/savings reflects what Grid Lens would actually execute,
        # not an unfiltered solver output (found 2026-09-18: this inflated a
        # battery-dispatch plan's projected grid import ~3x — see
        # GRIDLENS_CHECKLIST.md).
        from .dispatch_realism import realize_schedule
        result['schedule'] = realize_schedule(result['schedule'], dt_h=1.0)
        # Stamp each step with its true local hour-of-day/weekday — the same values the
        # LP was priced against (local_hods/local_dows above). A step's own 'hour' is an
        # elapsed-hour index from start_time, and `(start hour + index) % 24` drifts one
        # slot across a DST transition, so every consumer that needs a clock hour (the
        # day_profile charts, demand-peak scans) must read these instead (2026-10-16).
        for step in result['schedule']:
            t = step.get('hour', 0)
            if 0 <= t < len(local_hods):
                step['local_hour'] = local_hods[t]
                step['local_dow'] = local_dows[t]
                # ISO local datetime, so _compute_bill_items can ask the plan
                # which tier this hour was priced in (seasonal windows need the
                # date, not just the clock hour).
                step['local_dt'] = local_dts[t].isoformat()
        result['total_import_kwh'] = sum(s.get('import_kwh', 0.0) for s in result['schedule'])
        result['total_export_kwh'] = sum(s.get('export_kwh', 0.0) for s in result['schedule'])
        result['total_import_cost'] = sum(s.get('import_cost', 0.0) for s in result['schedule'])
        result['total_export_credit'] = sum(s.get('export_credit', 0.0) for s in result['schedule'])
        result['net_cost'] = result['total_import_cost'] - result['total_export_credit']
        _LOGGER.warning(
            "Realised     solver=%s  import=%.1f kWh ($%.2f)  export=%.1f kWh ($%.2f)  net=$%.2f",
            result.get('solver', '?'),
            result['total_import_kwh'], result['total_import_cost'],
            result['total_export_kwh'], result['total_export_credit'],
            result['net_cost'],
        )

        # Build a 24-h average day profile from the LP schedule so the dashboard
        # charts show plan-specific import/export patterns rather than historical data.
        N = len(deferrable_loads or [])
        hour_sums: dict = {h: {'import_kwh': 0.0, 'export_kwh': 0.0,
                                'import_cost': 0.0, 'export_credit': 0.0,
                                'import_rate_sum': 0.0, 'export_rate_sum': 0.0,
                                'charge_kwh': 0.0, 'discharge_kwh': 0.0,
                                'soc_percent': 0.0, 'deferrable_kwh': 0.0,
                                'solar_kwh': 0.0,
                                'deferrable_per_device': [0.0] * N,
                                'count': 0}
                           for h in range(24)}
        for step in result.get('schedule', []):
            hod = step['local_hour']
            s = hour_sums[hod]
            s['import_kwh']      += step.get('import_kwh', 0)
            s['export_kwh']      += step.get('export_kwh', 0)
            s['import_cost']     += step.get('import_cost', 0)
            s['export_credit']   += step.get('export_credit', 0)
            # The plan's actual per-interval rate (what it charged/paid THAT hour),
            # not cost/kwh — cost/kwh is 0 in any hour the LP happened not to
            # import/export, which for a battery-covered plan is roughly half the
            # day and leaves the price line full of gaps and misleading bridge
            # segments (2026-09-05: owner reported the buy line looking broken next
            # to a "working" sell line — same derivation, just gappier on THIS
            # plan). step['import_rate']/['export_rate'] is set by the optimizer for
            # every hour regardless of dispatch, so summing it gives a continuous
            # price curve for both directions.
            s['import_rate_sum'] += step.get('import_rate', 0)
            s['export_rate_sum'] += step.get('export_rate', 0)
            s['charge_kwh']      += step.get('charge_kwh', 0)
            s['discharge_kwh']   += step.get('discharge_kwh', 0)
            s['soc_percent']     += step.get('soc_percent', 0)
            s['deferrable_kwh']  += step.get('deferrable_kwh', 0)
            s['solar_kwh']       += step.get('solar_kwh', 0)
            per_dev = step.get('deferrable_per_device', [])
            for ii in range(min(N, len(per_dev))):
                s['deferrable_per_device'][ii] += per_dev[ii]
            s['count']           += 1
        day_profile = []
        for h in range(24):
            s = hour_sums[h]
            n = s['count'] or 1
            imp_kwh  = s['import_kwh']  / n
            exp_kwh  = s['export_kwh']  / n
            imp_cost = s['import_cost'] / n
            exp_cred = s['export_credit'] / n
            day_profile.append({
                'hour':                  h,
                'import_kwh':            round(imp_kwh,  4),
                'export_kwh':            round(exp_kwh,  4),
                'import_cost':           round(imp_cost, 4),
                'export_income':         round(exp_cred, 4),
                'import_rate':           round(s['import_rate_sum'] / n, 4),
                'export_rate':           round(s['export_rate_sum'] / n, 4),
                'charge_kwh':            round(s['charge_kwh']     / n, 4),
                'discharge_kwh':         round(s['discharge_kwh']  / n, 4),
                'soc_percent':           round(s['soc_percent']    / n, 1),
                'deferrable_kwh':        round(s['deferrable_kwh'] / n, 4),
                'solar_kwh':             round(s['solar_kwh']      / n, 4),
                'deferrable_per_device': [round(s['deferrable_per_device'][ii] / n, 4) for ii in range(N)],
            })
        result['day_profile'] = day_profile

        # Spikes: real historical intervals where this spot-priced plan's rate
        # went above 2x its own period-median — "Amber shines here" moments that
        # the hour-of-day averaged day_profile above dilutes into invisibility
        # (one spike day blended with ~29 ordinary days at the same hour-of-day).
        # Detected on the RAW schedule (one row per actual historical hour, real
        # dispatch), not the averaged profile, so the reported kWh/$ are what
        # really happened at that hour — not an average.
        #
        # Only meaningful for spot-priced plans (spot_series is not None): a
        # fixed/TOU plan's "spike" is just its scheduled peak window, which
        # recurs every day and isn't a spike in this sense.
        #
        # Median (not mean) as the "normal" baseline — a mean gets dragged up by
        # the very spikes being detected (self-defeating: a noisy month could
        # inflate "normal" past the spikes it should be flagging) and dragged
        # down by negative-price troughs, which are common and not spikes.
        #
        # Import and export are evaluated independently: export = RRP - a small
        # adder, so a wholesale spike shows up as a roughly proportional spike in
        # the export rate; import = RRP + a much larger fixed adder (network +
        # env + fees + margin), which dilutes the same wholesale spike's RATIO
        # relative to the (higher) import baseline — so under this "2x the
        # baseline" rule, export spikes are expected to be more common than
        # import spikes. That's a real property of retail tariff construction,
        # not a detection bug.
        spikes: list[dict] = []
        if spot_series is not None and result.get('schedule'):
            imp_all = [s.get('import_rate', 0.0) for s in result['schedule']]
            exp_all = [s.get('export_rate', 0.0) for s in result['schedule']]
            imp_median = statistics.median(imp_all) if imp_all else 0.0
            exp_median = statistics.median(exp_all) if exp_all else 0.0
            imp_threshold = imp_median * 2 if imp_median > 0 else None
            exp_threshold = exp_median * 2 if exp_median > 0 else None
            for step in result['schedule']:
                ir = step.get('import_rate', 0.0)
                er = step.get('export_rate', 0.0)
                is_imp = imp_threshold is not None and ir > imp_threshold
                is_exp = exp_threshold is not None and er > exp_threshold
                if not (is_imp or is_exp):
                    continue
                spike_dt = (start_time + timedelta(hours=step['hour'])).astimezone(tz)
                direction = 'both' if (is_imp and is_exp) else ('import' if is_imp else 'export')
                spikes.append({
                    'timestamp':     spike_dt.isoformat(),
                    'direction':     direction,
                    'import_rate':   round(ir, 4),
                    'export_rate':   round(er, 4),
                    'import_kwh':    round(step.get('import_kwh', 0.0), 3),
                    'export_kwh':    round(step.get('export_kwh', 0.0), 3),
                    'import_cost':   round(step.get('import_cost', 0.0), 3),
                    'export_credit': round(step.get('export_credit', 0.0), 3),
                })
            # Highest-rate first; cap the payload (a genuinely noisy month can
            # have dozens) — the card shows a handful with a "+N more" count.
            spikes.sort(key=lambda s: max(s['import_rate'], s['export_rate']), reverse=True)
            spikes = spikes[:25]
        result['spikes'] = spikes

        # Add daily supply charges
        days = len(hourly_solar) / 24
        supply_cost = plan.daily_supply_charge * days

        conditional_total = sum(
            c.get('amount', 0.0) for c in (result.get('conditional_credits') or {}).values()
        )
        total_cost = result['net_cost'] + supply_cost - conditional_total

        _LOGGER.info(
            f"Plan {plan.retailer} - {plan.plan_name} with OPTIMIZED battery: "
            f"import={result['total_import_kwh']:.1f}kWh (${result['total_import_cost']:.2f}), "
            f"export={result['total_export_kwh']:.1f}kWh (${result['total_export_credit']:.2f}), "
            f"supply=${supply_cost:.2f}, conditional_credits=${conditional_total:.2f}, "
            f"total=${total_cost:.2f}"
        )

        return total_cost, result

    def _calculate_plan_cost_simple(
        self, usage_data: list[dict], plan: RetailerPlan,
        spot_series: "tuple[dict, dict] | None" = None,
    ) -> float:
        """Calculate plan cost without battery optimization.

        Args:
            usage_data: Historical usage data
            plan: RetailerPlan instance
            spot_series: for a market-linked plan, ``(import_by_hour, _)`` from
                ``_spot_retail_rates`` — when given, each interval's import is
                priced at the real retail-from-RRP rate for its clock hour
                instead of the plan's static ``_split_capped_kwh`` bands (an
                hour missing from the map falls back to the bands). Export is
                not priced on this no-battery path for any plan today.

        Returns:
            Total cost for the plan
        """
        if not usage_data:
            return 0.0

        total_cost = 0.0

        # Calculate days in period
        first_timestamp = min(d["timestamp"] for d in usage_data)
        last_timestamp = max(d["timestamp"] for d in usage_data)
        days = (last_timestamp - first_timestamp).days + 1

        # Add daily supply charges
        total_cost += plan.daily_supply_charge * days

        # Calculate usage costs using plan's rate structure (cap-aware: splits
        # kWh across a capped rate's free portion and its post-cap rate once
        # daily_cap_kwh is exceeded for that calendar day).
        _spot_imp = spot_series[0] if spot_series else None
        total_kwh = 0
        daily_used: dict = {}
        cap_labels: dict = {}
        for usage in usage_data:
            timestamp = usage["timestamp"]
            kwh = usage["value"]
            total_kwh += kwh

            if _spot_imp is not None:
                _hk = timestamp.astimezone(timezone.utc).replace(
                    minute=0, second=0, microsecond=0)
                if _hk in _spot_imp:
                    total_cost += kwh * _spot_imp[_hk]
                    continue  # spot-priced: cap tiers don't apply to a market rate

            for rate, part_kwh, _tier_label in self._split_capped_kwh(
                    plan, "import", timestamp, kwh, daily_used, cap_labels):
                total_cost += part_kwh * rate

        _LOGGER.debug(
            f"Plan {plan.retailer} - {plan.plan_name}: {total_kwh:.2f} kWh, "
            f"supply: ${plan.daily_supply_charge * days:.2f}, total: ${total_cost:.2f}"
        )

        return total_cost


    def _build_hourly_profile(self, data: list[dict]) -> list[float]:
        """Convert usage data to hourly profile (kWh per hour).
        
        Args:
            data: List of dicts with 'timestamp', 'hour', 'value'
            
        Returns:
            List of hourly kWh values
        """
        if not data:
            return []
        
        # Group by hour and sum values
        hourly_values = {}
        for d in data:
            timestamp = d['timestamp']
            hour_key = timestamp.replace(minute=0, second=0, microsecond=0)
            
            if hour_key not in hourly_values:
                hourly_values[hour_key] = 0
            hourly_values[hour_key] += d['value']
        
        # Sort by timestamp and return as list
        sorted_hours = sorted(hourly_values.items())
        return [value for _, value in sorted_hours]

