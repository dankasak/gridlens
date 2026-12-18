"""Live-adjustable settings exposed as HA number entities — deliberately on the
dashboard/device page rather than only in the config-flow options, since these
are tuning knobs a user changes often, not one-time setup values.
"""
from __future__ import annotations

import inspect
import logging

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import (
    DOMAIN,
    CONF_HAS_BATTERY,
    CONF_MIN_EXPORT_PRICE,
    CONF_DEFERRABLE_LOAD_SENSORS,
    CONF_DEFERRABLE_LOAD_SWITCHES,
    CONF_DEFERRABLE_LOAD_MAX_KW,
    CONF_DEFERRABLE_LOAD_SETPOINT,
    CONF_DEFERRABLE_LOAD_MIN_CURRENT,
    CONF_DEFERRABLE_LOAD_SOC_SENSORS,
    CONF_DEFERRABLE_LOAD_SOC_CAPACITY_KWH,
    DEFAULT_SUPPLY_VOLTAGE,
    DEFAULT_MIN_CHARGE_CURRENT_A,
)
from .entity_lookup import async_get_energy_dashboard_names, resolve_device_name
from .reoptimize import request_reoptimize
from . import run_mode as rm

_LOGGER = logging.getLogger(__name__)


def _device_display_name(
    hass: HomeAssistant,
    sensor_id: str,
    control: str | None = None,
    dashboard_names: dict[str, str] | None = None,
) -> str:
    """Human name for a deferrable device, via the one shared resolver.

    This used to be its own resolver — `entry.name or entry.original_name`, then live
    `friendly_name`, then a humanized object_id — which is the shortcut switch.py's own
    comment calls out as "exactly the kind of name-mismatch-between-places drift" that
    `resolve_device_name` exists to prevent. It drifted exactly as predicted (2026-11-13):
    with the energy sensor as the only anchor and no Energy Dashboard label, every load on
    this rig's ECHONET aircons got its meter's name, so one load read "Dan's Aircon" on its
    control switch and "Dan's Aircon Measured cumulative power consumption" on its Today
    Boost, Daily Target and charge-target entities.

    Pass the load's **control** entity as well as its meter whenever the caller has one:
    the control entity names the appliance, and resolution is source-major across all
    anchors. `dashboard_names` should come from one `async_get_energy_dashboard_names`
    call per platform setup — see switch.py for why it must be awaited rather than read
    from a cache that isn't populated yet at this point in startup.
    """
    return resolve_device_name(
        hass, control or None, sensor_id, dashboard_names=dashboard_names
    ) or sensor_id.split(".", 1)[-1].replace("_", " ").title()


def _resolve_max_current_a(hass: HomeAssistant, controller, setpoint_id: str, max_kw: float) -> float:
    """Ceiling for the Max Current number's own ``native_max_value`` — the setpoint
    entity's own advertised max (A) if it publishes one (standard HA number-entity state
    attributes ``max``/``native_max_value``), else this device's configured max_kw
    converted to A via the controller's already-resolved voltage/phases
    (``controller.status()`` — see MODULATING_CONTRACT.md §3.4), falling back to
    DEFAULT_SUPPLY_VOLTAGE/single-phase if no controller instance exists yet (setup
    ordering — the modulating controller may not be constructed the very first time
    entities are added). This is only the entity's *default ceiling value* (the user can
    always dial it down), not a control-loop parameter, so an approximate fallback here
    is harmless — the controller's own clamp (cap_w) is what actually protects the
    hardware, using its own voltage/phases, independent of what this number shows.
    """
    state = hass.states.get(setpoint_id)
    if state is not None:
        raw = state.attributes.get("max", state.attributes.get("native_max_value"))
        try:
            if raw is not None and float(raw) > 0:
                return float(raw)
        except (TypeError, ValueError):
            pass
    voltage = DEFAULT_SUPPLY_VOLTAGE
    phases = 1
    if controller is not None:
        try:
            status = controller.status()
            voltage = float(status.get("voltage") or DEFAULT_SUPPLY_VOLTAGE)
            phases = int(status.get("phases") or 1)
        except Exception:  # noqa: BLE001 — a status() hiccup must not block entity setup
            voltage, phases = DEFAULT_SUPPLY_VOLTAGE, 1
    if voltage <= 0:
        voltage = DEFAULT_SUPPLY_VOLTAGE
    if phases <= 0:
        phases = 1
    if max_kw <= 0:
        return DEFAULT_MIN_CHARGE_CURRENT_A
    return round(max_kw * 1000.0 / (voltage * phases), 1)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    entities: list[NumberEntity] = []

    # One Energy Dashboard read for the whole platform; every per-device name below goes
    # through resolve_device_name with the load's control entity as well as its meter, so
    # a load is called the same thing here as on its control switch and in the cards.
    dashboard_names = await async_get_energy_dashboard_names(hass)
    switches_cfg = entry.data.get(CONF_DEFERRABLE_LOAD_SWITCHES, []) or []

    def _load_name(i: int, sensor_id: str) -> str:
        sw = switches_cfg[i] if i < len(switches_cfg) else ""
        return _device_display_name(hass, sensor_id, sw, dashboard_names)

    # min_export_price feeds two things: the battery LP's export pricing (needs a
    # battery — without one optimize_hourly_schedule never runs) and Greedy Consumption's
    # "export is being wasted" bar (needs a deferrable load). Offer the entity if either
    # applies, so a battery-less install with a pool pump can still say "don't run it to
    # dump solar I'd rather have sold above 5c".
    if entry.data.get(CONF_HAS_BATTERY, False) or entry.data.get(CONF_DEFERRABLE_LOAD_SENSORS):
        entities.append(GridLensMinExportPriceNumber(entry))

    # Override duration + forced-charge/discharge rate backing the Battery Control
    # Override select's options — only meaningful alongside that select, so gated on
    # the same battery control manager it shares.
    battery_mgr = hass.data.get(DOMAIN, {}).get(f"{entry.entry_id}_control")
    if battery_mgr is not None:
        entities.append(GridLensBatteryOverrideMinutesNumber(battery_mgr, entry))
        entities.append(GridLensBatteryOverridePowerNumber(battery_mgr, entry))

    # One-off export/discharge floor on the main battery ("keep at least 50% in
    # reserve until 7am Tuesday" ahead of a planned outage) — paired with
    # datetime.py's GridLensExportFloorUntilDateTime for the deadline half.
    # Plan-level (one instance per entry, not per device), same gating as the
    # min-export-price number above since both need a battery to mean anything.
    if entry.data.get(CONF_HAS_BATTERY, False):
        floor_store = hass.data.get(DOMAIN, {}).get(f"{entry.entry_id}_export_floor")
        entities.append(GridLensExportFloorPercentNumber(entry, floor_store))

    # One "today boost" override per configured deferrable device (Feature 2) —
    # independent of has_battery, since deferrable scheduling doesn't require one.
    sensors = entry.data.get(CONF_DEFERRABLE_LOAD_SENSORS, [])
    if sensors:
        store = hass.data.get(DOMAIN, {}).get(f"{entry.entry_id}_deferrable_overrides")
        max_kws = entry.data.get(CONF_DEFERRABLE_LOAD_MAX_KW, [])
        for i, sensor_id in enumerate(sensors):
            name = _load_name(i, sensor_id)
            max_kw = max_kws[i] if i < len(max_kws) else 3.5
            entities.append(
                GridLensDeferrableOverrideNumber(entry, store, sensor_id, name, max_kw)
            )

        # Daily Target: one master target (config-entry-wide) plus one per-device
        # target — independent of Today Boost, same device list.
        daily_target_store = hass.data.get(DOMAIN, {}).get(f"{entry.entry_id}_daily_targets")
        entities.append(GridLensMasterTargetPercentNumber(entry, daily_target_store))
        for i, sensor_id in enumerate(sensors):
            name = _load_name(i, sensor_id)
            entities.append(
                GridLensDeferrableTargetPercentNumber(entry, daily_target_store, sensor_id, name)
            )

    # Daily run-hours target (run_mode.py) per non-modulating deferrable device — same
    # device set as select.py's Run Mode. 0 = use the kWh history as before.
    run_store = hass.data.get(DOMAIN, {}).get(f"{entry.entry_id}_run_modes")
    if sensors and run_store is not None:
        setpoints_cfg = entry.data.get(CONF_DEFERRABLE_LOAD_SETPOINT, []) or []
        for i, sensor_id in enumerate(sensors):
            if not sensor_id or (i < len(setpoints_cfg) and setpoints_cfg[i]):
                continue
            entities.append(
                GridLensDailyRunHoursNumber(entry, run_store, sensor_id, _load_name(i, sensor_id))
            )

    # One ad-hoc charge-target percent per SOC-tracked deferrable device (paired with a
    # matching datetime.*_charge_target_time entity in datetime.py) — "100% by 7am
    # Saturday" before a trip. Gated on soc_sensor + soc_capacity_kwh being configured,
    # not on CONF_DEFERRABLE_LOAD_SENSORS alone: the target math needs a live SOC
    # reading and a capacity to compute how many kWh are actually needed, the same
    # requirement the day-0 SOC ceiling mechanism already has.
    soc_sensors = entry.data.get(CONF_DEFERRABLE_LOAD_SOC_SENSORS, [])
    soc_capacities = entry.data.get(CONF_DEFERRABLE_LOAD_SOC_CAPACITY_KWH, [])
    if soc_sensors:
        target_store = hass.data.get(DOMAIN, {}).get(f"{entry.entry_id}_charge_targets")
        for i, soc_sensor_id in enumerate(soc_sensors):
            capacity = soc_capacities[i] if i < len(soc_capacities) else 0.0
            if not soc_sensor_id or not capacity:
                continue
            if i >= len(sensors) or not sensors[i]:
                continue
            name = _load_name(i, sensors[i])
            entities.append(
                GridLensChargeTargetPercentNumber(entry, target_store, sensors[i], name)
            )

        # Long-term minimum SOC (soc_min.py) — same SOC-tracked device set as the charge
        # target above: "try to stay above 50%" instead of charging the daily average.
        soc_min_store = hass.data.get(DOMAIN, {}).get(f"{entry.entry_id}_soc_min")
        if soc_min_store is not None:
            for i, soc_sensor_id in enumerate(soc_sensors):
                capacity = soc_capacities[i] if i < len(soc_capacities) else 0.0
                if not soc_sensor_id or not capacity or i >= len(sensors) or not sensors[i]:
                    continue
                name = _load_name(i, sensors[i])
                entities.append(GridLensMinSocNumber(entry, soc_min_store, sensors[i], name, "percent"))
                entities.append(GridLensMinSocNumber(entry, soc_min_store, sensors[i], name, "value"))

    # One "max current" ceiling per modulating ("type 2") deferrable device — a user cap
    # on the current GridLens may command, on top of whatever the plan/greedy logic
    # decides (MODULATING_CONTRACT.md §6). Gated on CONF_DEFERRABLE_LOAD_SETPOINT[i] being
    # set, exactly like ModulatingLoadController's own type-2 test — this key is absent
    # from every config entry saved before this feature, so an existing on/off or
    # forecast-only device gains no new entity here.
    setpoints = entry.data.get(CONF_DEFERRABLE_LOAD_SETPOINT, [])
    if setpoints:
        min_currents = entry.data.get(CONF_DEFERRABLE_LOAD_MIN_CURRENT, [])
        max_kws = entry.data.get(CONF_DEFERRABLE_LOAD_MAX_KW, [])
        # LoadControlManager builds one ModulatingLoadController per modulating device,
        # keyed by the same list index as everywhere else (control/load_control_manager.py).
        # It may legitimately be absent (setup failed, or this is the very first entity
        # pass before the manager exists) — GridLensModulatingMaxCurrentNumber tolerates a
        # None controller and simply can't push its value anywhere until one shows up.
        load_mgr = hass.data.get(DOMAIN, {}).get(f"{entry.entry_id}_load_control")
        for i, setpoint_id in enumerate(setpoints):
            if not setpoint_id:
                continue
            controller = load_mgr.controllers.get(i) if load_mgr is not None else None
            name = _load_name(i, sensors[i]) if i < len(sensors) else setpoint_id
            min_a = min_currents[i] if i < len(min_currents) and min_currents[i] else DEFAULT_MIN_CHARGE_CURRENT_A
            max_kw = max_kws[i] if i < len(max_kws) else 0.0
            max_a = _resolve_max_current_a(hass, controller, setpoint_id, float(max_kw))
            entities.append(
                GridLensModulatingMaxCurrentNumber(
                    entry, controller, i, name, setpoint_id, float(min_a), max_a,
                    sensor_id=sensors[i] if i < len(sensors) else "",
                )
            )

    if entities:
        async_add_entities(entities)


class GridLensMinExportPriceNumber(RestoreEntity, NumberEntity):
    """Below this feed-in price, surplus solar/battery power is routed to a
    deferrable load or held in the battery instead of exported cheaply. Two
    consumers: the battery LP's export pricing (battery_optimizer.py's
    min_export_price) and Greedy Consumption's "export is being wasted" bar
    (load_control_manager.py's _min_export_price / load_controller.py's
    _greedy_wants_on) — a load with Greedy enabled will run to soak export
    priced at or below this instead of selling it. 0 = disabled — always export
    at whatever the plan pays, and Greedy's export bar stays at "≤ $0".

    Restores its last value across restarts (RestoreEntity); this entity's
    state IS the live setting — battery_optimizer picks up a change on the
    optimizer's next run (advisory re-plans every 2 minutes) and load control
    on its next 5-minute tick, no restart or reconfigure needed. See
    runtime_settings.get_live_number.
    """

    _attr_has_entity_name = True
    _attr_name = "Minimum Export Price"
    _attr_icon = "mdi:transmission-tower-export"
    _attr_native_min_value = 0.0
    _attr_native_max_value = 50.0
    _attr_native_step = 0.5
    _attr_native_unit_of_measurement = "c/kWh"
    _attr_mode = NumberMode.BOX

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry_id = entry.entry_id
        self._attr_unique_id = f"{entry.entry_id}_min_export_price"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "Grid Lens",
            "manufacturer": "Grid Lens",
        }
        # Only reachable on a fresh install before any prior state exists —
        # config-flow no longer sets this key, so it's always 0.0 in practice.
        self._attr_native_value = entry.data.get(CONF_MIN_EXPORT_PRICE, 0.0)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state not in ("unknown", "unavailable"):
            try:
                self._attr_native_value = float(last.state)
            except ValueError:
                pass

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self.async_write_ha_state()
        request_reoptimize(self.hass, self._entry_id)


class GridLensBatteryOverrideMinutesNumber(RestoreEntity, NumberEntity):
    """Override duration (minutes) for the Battery Control Override select
    (select.py's GridLensBatteryControlOverrideSelect) — how long a chosen Pause or
    forced action (Maximum Self-consumption / Standby / Force Charge / Force
    Discharge) holds before GridLens reverts to Auto. Read at selection time by
    whichever option fires (override_pause()/override_force()), not baked into the
    option strings themselves, so one duration control serves all of them.

    Purely a UI preference restored via RestoreEntity, not persisted in
    ControlManager's own Store: losing it on a cold update just resets the default to
    60 minutes, not a safety-relevant regression the way losing an in-progress
    override's own deadline would be (that's why *that* lives in the Store instead —
    see control/manager.py's override_pause()/override_force()).
    """

    _attr_has_entity_name = True
    _attr_name = "Battery Override Minutes"
    _attr_icon = "mdi:timer-cog-outline"
    _attr_native_min_value = 5.0
    _attr_native_max_value = 1440.0
    _attr_native_step = 5.0
    _attr_native_unit_of_measurement = "min"
    _attr_mode = NumberMode.BOX

    def __init__(self, manager, entry: ConfigEntry) -> None:
        self._manager = manager
        self._attr_unique_id = f"{entry.entry_id}_battery_override_minutes"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "Grid Lens",
            "manufacturer": "Grid Lens",
        }
        self._attr_native_value = manager.custom_override_minutes

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None:
            try:
                value = max(5.0, float(last.state))
            except (TypeError, ValueError):
                value = None
            if value is not None:
                self._manager.custom_override_minutes = value
                self._attr_native_value = value
        self.async_write_ha_state()

    @property
    def extra_state_attributes(self) -> dict:
        # Mirrors select.py's GridLensBatteryControlOverrideSelect own
        # "battery_control_override_role" marker so a card can auto-discover both
        # entities by scanning for the role, the same pattern _resolveDeferLoads()
        # and friends use elsewhere — no hardcoded entity_id, works on any install.
        return {"battery_control_override_role": "minutes"}

    async def async_set_native_value(self, value: float) -> None:
        self._manager.custom_override_minutes = value
        self._attr_native_value = value
        self.async_write_ha_state()


class GridLensBatteryOverridePowerNumber(RestoreEntity, NumberEntity):
    """Rate (W) for the Battery Control Override select's "Force Charge" / "Force
    Discharge" options — the one knob shared by both directions, since a user picks
    one action at a time anyway. Pre-filled from the configured max charge rate (the
    same ceiling the LP plan itself uses) as a sensible starting point, not a limit:
    BatteryController._clamp_power() enforces the real max_charge_w/max_discharge_w
    ceiling server-side regardless of what this is set to, so the range here is
    deliberately generous rather than hand-matched to any one install's hardware.

    Purely a UI preference restored via RestoreEntity, not persisted in
    ControlManager's own Store — same reasoning as GridLensBatteryOverrideMinutesNumber
    above.
    """

    _attr_has_entity_name = True
    _attr_name = "Battery Override Power"
    _attr_icon = "mdi:lightning-bolt"
    _attr_native_min_value = 0.0
    _attr_native_max_value = 20000.0
    _attr_native_step = 100.0
    _attr_native_unit_of_measurement = "W"
    _attr_mode = NumberMode.BOX

    def __init__(self, manager, entry: ConfigEntry) -> None:
        self._manager = manager
        self._attr_unique_id = f"{entry.entry_id}_battery_override_power_w"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "Grid Lens",
            "manufacturer": "Grid Lens",
        }
        self._attr_native_value = manager.custom_override_power_w

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None:
            try:
                value = max(0.0, float(last.state))
            except (TypeError, ValueError):
                value = None
            if value is not None:
                self._manager.custom_override_power_w = value
                self._attr_native_value = value
        self.async_write_ha_state()

    @property
    def extra_state_attributes(self) -> dict:
        return {"battery_control_override_role": "power"}

    async def async_set_native_value(self, value: float) -> None:
        self._manager.custom_override_power_w = value
        self._attr_native_value = value
        self.async_write_ha_state()


class GridLensDeferrableOverrideNumber(NumberEntity):
    """Override of one deferrable device's daily kWh target — e.g. "charge the EV
    more today, I'm driving far". Beats the 14-day historical average
    AdvisoryCoordinator would otherwise use, until explicitly cleared back to 0
    (see deferrable_overrides.DeferrableOverrideStore) — it does NOT auto-revert
    at midnight. A carried-over boost raises a persistent notification once per
    day instead of silently reverting or silently running forever.

    Reads/writes through the shared DeferrableOverrideStore rather than RestoreEntity:
    the store is the single source of truth for whether an override is set, so
    mirroring it through RestoreEntity would just be a second, potentially
    inconsistent copy of the same value.
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:calendar-clock"
    _attr_native_min_value = 0.0
    _attr_native_step = 0.5
    _attr_native_unit_of_measurement = "kWh"
    _attr_mode = NumberMode.BOX

    def __init__(self, entry: ConfigEntry, store, sensor_id: str, name: str, max_kw: float) -> None:
        self._store = store
        self._sensor_id = sensor_id
        self._attr_name = f"{name} Today Boost"
        self._attr_unique_id = f"{entry.entry_id}_deferrable_override_{sensor_id}"
        self._attr_native_max_value = max(1.0, max_kw * 24)
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "Grid Lens",
            "manufacturer": "Grid Lens",
        }
        self._attr_native_value = 0.0

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._store is not None:
            self._attr_native_value = await self._store.async_get(self._sensor_id)

    @property
    def extra_state_attributes(self) -> dict:
        # Real state attribute (unlike unique_id, which is registry-only and invisible
        # to the frontend) so Lovelace cards can auto-discover boost entities by
        # fingerprint — see grid-lens-boost-tuning-card.js's _resolveBoosts().
        return {"deferrable_sensor_id": self._sensor_id}

    async def async_set_native_value(self, value: float) -> None:
        if self._store is not None:
            await self._store.async_set(self._sensor_id, value)
        self._attr_native_value = value if value > 0 else 0.0
        self.async_write_ha_state()


class GridLensDailyRunHoursNumber(NumberEntity):
    """Run this device for N hours a day (run_mode.py) — replaces the 14-day kWh average
    as its daily baseline with N × max kW, and counts today's progress from the control
    entity's real on-time. 0 = off (kWh history as before). Ignored while the device's
    Run Mode is "Always run in schedule". Store-backed, same as the Run Mode select."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:timer-outline"
    _attr_native_min_value = 0.0
    _attr_native_max_value = rm.MAX_HOURS
    _attr_native_step = 0.5
    _attr_native_unit_of_measurement = "h"
    _attr_mode = NumberMode.BOX

    def __init__(self, entry: ConfigEntry, store, sensor_id: str, name: str) -> None:
        self._store = store
        self._entry_id = entry.entry_id
        self._sensor_id = sensor_id
        self._attr_name = f"{name} Daily Run Hours"
        self._attr_unique_id = f"{entry.entry_id}_daily_run_hours_{sensor_id}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "Grid Lens",
            "manufacturer": "Grid Lens",
        }
        self._attr_native_value = 0.0

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        from homeassistant.helpers.dispatcher import async_dispatcher_connect
        from .run_mode_store import update_signal

        self._attr_native_value = await self._store.async_get_hours(self._sensor_id)

        async def _on_update(sensor_id: str) -> None:
            if sensor_id == self._sensor_id:
                self._attr_native_value = self._store.cached_hours(sensor_id)
                self.async_write_ha_state()

        self.async_on_remove(
            async_dispatcher_connect(self.hass, update_signal(self._entry_id), _on_update)
        )

    @property
    def extra_state_attributes(self) -> dict:
        # Deliberately NOT deferrable_sensor_id — see GridLensRunModeSelect: the Today
        # Boost finders (boost-tuning card, resolveBoostEidFor, the Power Flow popup) treat
        # any number.* carrying it without a role marker as a boost.
        return {"run_mode_sensor_id": self._sensor_id, "run_hours_role": "number"}

    async def async_set_native_value(self, value: float) -> None:
        await self._store.async_set(self._sensor_id, hours=value)
        self._attr_native_value = self._store.cached_hours(self._sensor_id)
        self.async_write_ha_state()


class GridLensMinSocNumber(NumberEntity):
    """Long-term minimum SOC for an SOC-tracked device (soc_min.py): ``role="percent"``
    is the minimum itself (0 = off — the device keeps its usual daily-kWh target);
    ``role="value"`` is the $/kWh the optimiser will pay at most to hold it (above that
    import price it lets the SOC dip instead). Store-backed, synced via update_signal."""

    _attr_has_entity_name = True

    def __init__(self, entry: ConfigEntry, store, sensor_id: str, name: str, role: str) -> None:
        from . import soc_min as sm

        self._store = store
        self._entry_id = entry.entry_id
        self._sensor_id = sensor_id
        self._role = role
        if role == "percent":
            self._attr_name = f"{name} Minimum SOC"
            self._attr_unique_id = f"{entry.entry_id}_soc_min_percent_{sensor_id}"
            self._attr_icon = "mdi:battery-arrow-down-outline"
            self._attr_native_min_value = 0.0
            self._attr_native_max_value = 100.0
            self._attr_native_step = 5.0
            self._attr_native_unit_of_measurement = "%"
            self._attr_mode = NumberMode.SLIDER
        else:
            self._attr_name = f"{name} Minimum SOC Max Price"
            self._attr_unique_id = f"{entry.entry_id}_soc_min_value_{sensor_id}"
            self._attr_icon = "mdi:cash-lock"
            self._attr_native_min_value = 0.0
            self._attr_native_max_value = sm.MAX_VALUE
            self._attr_native_step = 0.01
            self._attr_native_unit_of_measurement = "$/kWh"
            self._attr_mode = NumberMode.BOX
            self._attr_entity_category = EntityCategory.CONFIG
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "Grid Lens",
            "manufacturer": "Grid Lens",
        }
        self._attr_native_value = self._read()

    def _read(self) -> float:
        if self._role == "percent":
            return self._store.cached_percent(self._sensor_id)
        return self._store.cached_value(self._sensor_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        from homeassistant.helpers.dispatcher import async_dispatcher_connect
        from .soc_min_store import update_signal

        await self._store.async_load()
        self._attr_native_value = self._read()

        async def _on_update(sensor_id: str) -> None:
            if sensor_id == self._sensor_id:
                self._attr_native_value = self._read()
                self.async_write_ha_state()

        self.async_on_remove(
            async_dispatcher_connect(self.hass, update_signal(self._entry_id), _on_update)
        )

    @property
    def extra_state_attributes(self) -> dict:
        # Deliberately NOT deferrable_sensor_id — see GridLensDailyRunHoursNumber: the
        # Today Boost finders treat any number.* carrying it without a role as a boost.
        return {"soc_min_sensor_id": self._sensor_id, "soc_min_role": self._role}

    async def async_set_native_value(self, value: float) -> None:
        if self._role == "percent":
            await self._store.async_set(self._sensor_id, percent=value)
        else:
            await self._store.async_set(self._sensor_id, value=value)
        self._attr_native_value = self._read()
        self.async_write_ha_state()


class GridLensChargeTargetPercentNumber(NumberEntity):
    """The percent half of an ad-hoc, one-off charge target — e.g. "100%" of "100% by
    7am Saturday" before a trip — paired with datetime.py's
    GridLensChargeTargetTimeDateTime for the deadline half. 0 = no target (the
    companion datetime entity's value is then ignored — see charge_target.read_target,
    both halves are required for a target to be considered set).

    Unlike GridLensDeferrableOverrideNumber's "Today Boost" (no natural end condition,
    so it persists until manually cleared), this target auto-clears itself once the
    live SOC reaches it or its own deadline passes (ChargeTargetStore.async_get_active)
    — so this entity's displayed value can go back to 0 on its own between visits,
    same as an alarm clock resetting once it's gone off, not a bug.

    Reads/writes through the shared ChargeTargetStore, merging with whatever the
    companion datetime entity already wrote — writing only this half must not blank
    out an already-set deadline (or vice versa in the datetime entity).
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:battery-clock"
    _attr_native_min_value = 0.0
    _attr_native_max_value = 100.0
    _attr_native_step = 1.0
    _attr_native_unit_of_measurement = "%"
    _attr_mode = NumberMode.BOX

    def __init__(self, entry: ConfigEntry, store, sensor_id: str, name: str) -> None:
        self._store = store
        self._entry_id = entry.entry_id
        self._sensor_id = sensor_id
        self._attr_name = f"{name} Charge Target Percent"
        self._attr_unique_id = f"{entry.entry_id}_charge_target_percent_{sensor_id}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "Grid Lens",
            "manufacturer": "Grid Lens",
        }
        self._attr_native_value = 0.0

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        await self._refresh_from_store()
        if self._store is not None:
            from .charge_target_store import update_signal
            from homeassistant.helpers.dispatcher import async_dispatcher_connect

            async def _on_update(sensor_id: str) -> None:
                if sensor_id == self._sensor_id:
                    await self._refresh_from_store()
                    self.async_write_ha_state()

            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass, update_signal(self._entry_id), _on_update,
                )
            )

    async def _refresh_from_store(self) -> None:
        # Re-reads whatever is currently stored — used both on startup and whenever the
        # OTHER write path (the grid_lens.set_charge_target/clear_charge_target services,
        # or the store's own auto-clear-on-reach-or-expiry) changes the target out from
        # under this entity, so it doesn't keep showing a stale value it didn't itself
        # write (see charge_target_store.update_signal).
        if self._store is None:
            return
        raw = await self._store.async_get_raw(self._sensor_id)
        self._attr_native_value = raw["percent"] if raw else 0.0

    @property
    def extra_state_attributes(self) -> dict:
        # charge_target_role distinguishes this from a plain Today Boost number (which
        # carries deferrable_sensor_id too, but not this) — grid-lens-charge-target-card.js
        # pairs this with the matching datetime entity by deferrable_sensor_id.
        return {"deferrable_sensor_id": self._sensor_id, "charge_target_role": "percent"}

    async def async_set_native_value(self, value: float) -> None:
        if self._store is not None:
            existing = await self._store.async_get_raw(self._sensor_id)
            target_iso = existing["target_iso"] if existing else ""
            await self._store.async_set(self._sensor_id, value, target_iso)
        self._attr_native_value = value if value > 0 else 0.0
        self.async_write_ha_state()


class GridLensExportFloorPercentNumber(NumberEntity):
    """The percent half of an ad-hoc, one-off export/discharge floor on the main
    battery — e.g. "50%" of "keep at least 50% in reserve until 7am Tuesday"
    ahead of a planned grid outage — paired with datetime.py's
    GridLensExportFloorUntilDateTime for the deadline half. 0 = no floor (the
    companion datetime entity's value is then ignored — see
    export_floor.read_target, both halves are required for a floor to be
    considered active).

    The mirror image of GridLensChargeTargetPercentNumber: that raises the
    LP's ceiling to force charging UP to a target by a deadline; this raises
    the LP's lower bound so the optimizer may still discharge/export freely
    for economics, but never below this floor, until the deadline passes —
    after which it auto-clears and normal cost-optimal dispatch resumes (see
    FEATURES.md's Export Floor entry).

    Plan-level (one instance per config entry) rather than per-device, since
    there is exactly one main battery per install — unlike the charge target
    above, which is one per SOC-tracked deferrable device.
    """

    _attr_has_entity_name = True
    _attr_name = "Export Floor Percent"
    _attr_icon = "mdi:battery-lock"
    _attr_native_min_value = 0.0
    _attr_native_max_value = 100.0
    _attr_native_step = 1.0
    _attr_native_unit_of_measurement = "%"
    _attr_mode = NumberMode.BOX

    def __init__(self, entry: ConfigEntry, store) -> None:
        self._store = store
        self._entry_id = entry.entry_id
        self._attr_unique_id = f"{entry.entry_id}_export_floor_percent"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "Grid Lens",
            "manufacturer": "Grid Lens",
        }
        self._attr_native_value = 0.0

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        await self._refresh_from_store()
        if self._store is not None:
            from .export_floor_store import update_signal
            from homeassistant.helpers.dispatcher import async_dispatcher_connect

            async def _on_update() -> None:
                await self._refresh_from_store()
                self.async_write_ha_state()

            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass, update_signal(self._entry_id), _on_update,
                )
            )

    async def _refresh_from_store(self) -> None:
        # See GridLensChargeTargetPercentNumber._refresh_from_store — same
        # reasoning, kept in sync via export_floor_store.update_signal.
        if self._store is None:
            return
        raw = await self._store.async_get_raw()
        self._attr_native_value = raw["percent"] if raw else 0.0

    @property
    def extra_state_attributes(self) -> dict:
        # export_floor_role distinguishes this from any other number entity;
        # grid-lens-export-floor-card.js pairs this with the matching datetime
        # entity by config_entry_id — unlike the per-device charge target pair
        # (paired by deferrable_sensor_id), there's no device key here, so a
        # multi-site install (more than one Grid Lens config entry) needs an
        # explicit shared key to pair the right percent/until entities together
        # rather than, say, entity_id string-matching.
        return {"export_floor_role": "percent", "config_entry_id": self._entry_id}

    async def async_set_native_value(self, value: float) -> None:
        if self._store is not None:
            existing = await self._store.async_get_raw()
            until_iso = existing["until_iso"] if existing else ""
            await self._store.async_set(value, until_iso)
        self._attr_native_value = value if value > 0 else 0.0
        self.async_write_ha_state()


class GridLensMasterTargetPercentNumber(NumberEntity):
    """Daily Target master percent — the default percent-of-average daily kWh
    target applied to every deferrable device that has no explicit per-device
    override of its own (see GridLensDeferrableTargetPercentNumber). "It's
    raining, dial everything back to 60%" without having to touch each device
    individually.

    Named "Daily Target", not "Tomorrow" (its original name, changed
    2026-09-22): the scaled figure applies to EVERY day in the advisory LP's
    rolling horizon, not one calendar date, and takes effect from the next
    advisory tick (~2 min) regardless of what time of day you set it — a
    rainy-morning change applies to whatever's left of today too, not just
    tomorrow. See daily_target_rules.py's docstring and FEATURES.md §9b.

    100 = every un-pinned device uses its normal 14-day historical average
    unchanged (today's behaviour). Supports >100% (e.g. 150% to top everything
    up ahead of a few cloudy days). Reads/writes through the shared
    DailyTargetStore; like Today Boost this persists until explicitly changed
    back — see daily_target_rules.py's docstring for why it does NOT
    auto-revert to 100% at midnight.
    """

    _attr_has_entity_name = True
    _attr_name = "Daily Target — All Devices"
    _attr_icon = "mdi:weather-partly-rainy"
    _attr_native_min_value = 0.0
    _attr_native_max_value = 300.0
    _attr_native_step = 5.0
    _attr_native_unit_of_measurement = "%"
    _attr_mode = NumberMode.SLIDER

    def __init__(self, entry: ConfigEntry, store) -> None:
        self._store = store
        self._entry_id = entry.entry_id
        self._attr_unique_id = f"{entry.entry_id}_daily_target_master"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "Grid Lens",
            "manufacturer": "Grid Lens",
        }
        self._attr_native_value = 100.0

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._store is not None:
            self._attr_native_value = await self._store.async_get_master()
            from .daily_targets import update_signal
            from homeassistant.helpers.dispatcher import async_dispatcher_connect

            async def _on_update(_key: str) -> None:
                # Re-reads on ANY key's signal, not just MASTER_KEY: cheap (one store
                # read, no I/O), and a device-key signal just re-confirms the same
                # master value rather than doing anything wrong.
                self._attr_native_value = await self._store.async_get_master()
                self.async_write_ha_state()

            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass, update_signal(self._entry_id), _on_update,
                )
            )

    @property
    def extra_state_attributes(self) -> dict:
        # daily_target_scope lets a card find this one entity unambiguously (no
        # deferrable_sensor_id to join on — it's config-entry-wide, not per-device).
        return {"daily_target_scope": "master"}

    async def async_set_native_value(self, value: float) -> None:
        if self._store is not None:
            await self._store.async_set_master(value)
        self._attr_native_value = value
        self.async_write_ha_state()


class GridLensDeferrableTargetPercentNumber(NumberEntity):
    """Daily Target per-device percent-of-average daily kWh target — "the EV
    battery is big enough that I don't need a full charge every day, dial it
    to 40%" or "skip hot water, it's going to rain, dial to 0%". Scales what
    AdvisoryCoordinator treats as this device's daily_kwh target (see
    advisory/coordinator.py's _apply_daily_targets) before Today Boost's own
    same-day absolute override (if active) is applied on top — Today Boost
    still wins outright when both are set, since it's a more specific "I need
    X kWh today" signal than a percent-of-average.

    Named "Daily Target", not "Tomorrow" (its original name, changed
    2026-09-22): it takes effect from the next advisory tick (~2 min)
    regardless of what time of day you change it, and applies to every day in
    the rolling horizon, not one calendar date — dialing this down at 8am on a
    rainy morning caps what's left of TODAY too, it isn't scoped to tomorrow.
    It only affects energy not yet drawn, though — it can't claw back a charge
    that already finished earlier in the day. See daily_target_rules.py's
    docstring and FEATURES.md §9b.

    Displayed value is always the device's *effective* percent: its own pin if
    one is set, otherwise whatever the master slider currently reads (see
    extra_state_attributes' is_override to tell the two apart in the card).
    Supports >100%. Unlike Today Boost, 0% is a legitimate explicit value here
    (skip the device), so writing 0 does NOT clear the override the way it
    does for Today Boost — clearing is a separate "reset to master" action
    (see DailyTargetStore.async_clear / the grid_lens.clear_daily_target
    service), which the card exposes as its own button.
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:weather-partly-rainy"
    _attr_native_min_value = 0.0
    _attr_native_max_value = 300.0
    _attr_native_step = 5.0
    _attr_native_unit_of_measurement = "%"
    _attr_mode = NumberMode.SLIDER

    def __init__(self, entry: ConfigEntry, store, sensor_id: str, name: str) -> None:
        self._store = store
        self._entry_id = entry.entry_id
        self._sensor_id = sensor_id
        self._attr_name = f"{name} Daily Target"
        self._attr_unique_id = f"{entry.entry_id}_daily_target_{sensor_id}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "Grid Lens",
            "manufacturer": "Grid Lens",
        }
        self._attr_native_value = 100.0
        self._is_override = False
        self._master_percent = 100.0

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        await self._refresh_from_store()
        if self._store is not None:
            from .daily_targets import MASTER_KEY, update_signal
            from homeassistant.helpers.dispatcher import async_dispatcher_connect

            async def _on_update(key: str) -> None:
                # Repaint on our OWN sensor_id changing (pinned/cleared via the
                # service, bypassing our own async_set_native_value) or on MASTER_KEY
                # changing (we may be displaying it right now, unpinned) — any other
                # device's key is irrelevant to us.
                if key == self._sensor_id or key == MASTER_KEY:
                    await self._refresh_from_store()
                    self.async_write_ha_state()

            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass, update_signal(self._entry_id), _on_update,
                )
            )

    async def _refresh_from_store(self) -> None:
        if self._store is None:
            return
        self._is_override = await self._store.async_is_override(self._sensor_id)
        self._master_percent = await self._store.async_get_master()
        self._attr_native_value = await self._store.async_get_effective(self._sensor_id)

    @property
    def extra_state_attributes(self) -> dict:
        # deferrable_sensor_id is the same join-key convention Today Boost and the
        # charge-target entities use, but that attribute ALONE is ambiguous — both
        # Today Boost (number.py:270) and the charge-target percent (number.py's
        # GridLensChargeTargetPercentNumber, ~line 352) already carry only
        # deferrable_sensor_id on an SOC-tracked device, so a naive
        # `a.deferrable_sensor_id === energyEntity` scan (e.g. this card family's
        # existing _boostFor()) can't tell entities of different roles apart —
        # pre-existing, not introduced here. daily_target_scope disambiguates
        # THIS entity's own role so a new card's resolver doesn't repeat that
        # mistake for a third time.
        return {
            "deferrable_sensor_id": self._sensor_id,
            "daily_target_scope": "device",
            "is_override": self._is_override,
            "master_percent": self._master_percent,
        }

    async def async_set_native_value(self, value: float) -> None:
        # Any explicit write — including 0 — pins this device away from the master;
        # see the class docstring for why 0 can't double as "clear" here.
        if self._store is not None:
            await self._store.async_set(self._sensor_id, value)
        self._attr_native_value = value
        self._is_override = True
        self.async_write_ha_state()


class GridLensModulatingMaxCurrentNumber(RestoreEntity, NumberEntity):
    """User ceiling (A) on the current GridLens may command a modulating ("type 2") EV
    charger — a `number.*` setpoint entity configured per MODULATING_CONTRACT.md §2/§6,
    as opposed to a plain on/off `switch.*`/`climate.*` load. Wired straight through to
    the device's ``ModulatingLoadController.set_current_cap_a()``, which folds it into
    the commanded envelope on every fast (30 s) tick: ``cap_w = min(max_w, this ceiling,
    the setpoint entity's own native max)`` — see ``modulate()``'s clamp step in
    control/modulating_controller.py. This entity never talks to hardware itself; it only
    ever narrows what the controller is allowed to command.

    RestoreEntity, not the shared-Store pattern GridLensDeferrableOverrideNumber uses
    above: this is a durable "don't let GridLens command more than X A on this circuit"
    limit a user sets once and rarely revisits, not a rolling daily override with its own
    carry-over-notification semantics — a plain restored number is the right amount of
    persistence here (see feedback_restore_entity_deadman_race in project memory for the
    one case where RestoreEntity was rejected for GridLens control state: that one had a
    deadman that force-clears intent on every reload, which doesn't apply to this value —
    nothing here ever resets it out from under the user).

    Defaults to its own max (no restriction out of the box) — the point of this control
    is "let the user turn it DOWN from what the hardware/plan would otherwise use", not
    "start pre-throttled and confuse everyone about why charging is slow".
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:current-ac"
    _attr_native_unit_of_measurement = "A"
    _attr_native_step = 0.5
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        entry: ConfigEntry,
        controller,
        index: int,
        name: str,
        setpoint_entity_id: str,
        min_a: float,
        max_a: float,
        sensor_id: str = "",
    ) -> None:
        self._controller = controller
        self._index = index
        self._setpoint_entity_id = setpoint_entity_id
        self._sensor_id = sensor_id
        self._attr_name = f"{name} Max Current"
        # Keyed by sensor_id (this device's CONF_DEFERRABLE_LOAD_SENSORS entry), not
        # `index` — index is just this device's current position in the config list and
        # shifts on a reorder/insertion (see __init__.py._migrate_deferrable_positional_
        # unique_ids). Falls back to index only if sensor_id wasn't resolved, which
        # shouldn't happen for a real config but keeps this from ever emitting a blank
        # unique_id.
        self._attr_unique_id = f"{entry.entry_id}_deferrable_max_current_{sensor_id or index}"
        self._entry_id = entry.entry_id
        self._attr_native_min_value = min_a
        self._attr_native_max_value = max_a
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "Grid Lens",
            "manufacturer": "Grid Lens",
        }
        self._attr_native_value = max_a  # unrestricted out of the box

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state not in ("unknown", "unavailable"):
            try:
                self._attr_native_value = max(
                    self._attr_native_min_value,
                    min(self._attr_native_max_value, float(last.state)),
                )
            except ValueError:
                pass
        # Push the restored (or default) ceiling into the controller now — otherwise a
        # restart would silently leave the controller at ITS OWN default (unrestricted)
        # until the user happens to touch this slider again, quietly discarding a
        # previously-set limit for a whole session.
        await self._push_to_controller(self._attr_native_value)
        self.async_write_ha_state()

    @property
    def extra_state_attributes(self) -> dict:
        # Three join keys, because a card has to find this entity by attribute
        # fingerprint alone (never by naming convention — FEATURES.md §10):
        # * `deferrable_sensor_id` is THE canonical per-device key across this
        #   integration — the schedule store, Today Boost and the deferrable_loads sensor
        #   attribute all key off the device's energy sensor id, so a card that already
        #   resolved a device has this in hand.
        # * `role` disambiguates which of a device's several GridLens-owned numbers this
        #   is, matching the greedy switches' own `role` discriminator in switch.py.
        # * `setpoint_entity` is the fallback for a modulating device whose energy sensor
        #   is a synthetic/estimated one, where the card may only know the setpoint.
        return {
            "deferrable_sensor_id": self._sensor_id,
            "role": "max_current",
            "setpoint_entity": self._setpoint_entity_id,
        }

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        await self._push_to_controller(value)
        self.async_write_ha_state()
        # The plan sizes this device's per-slot draw from the same ceiling
        # (AdvisoryCoordinator._planning_max_kw), so replan now rather than at the
        # next scheduled tick.
        request_reoptimize(self.hass, self._entry_id)

    async def _push_to_controller(self, value: float) -> None:
        # The controller may not exist yet (setup ordering, entitlement pending) or may
        # not be a modulating one (config drift, e.g. the setpoint entity was removed out
        # from under an existing device) — set_current_cap_a() is only guaranteed on
        # ModulatingLoadController, never on the plain on/off DeferrableLoadController.
        # Guard rather than assume, and never let a controller-side hiccup break this
        # entity's own write — same "never raise" discipline as every actuation path in
        # this integration.
        setter = getattr(self._controller, "set_current_cap_a", None)
        if setter is None:
            return
        try:
            result = setter(value)
            if inspect.isawaitable(result):
                await result
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Max Current ceiling push failed for %s: %s", self._attr_name, err)
