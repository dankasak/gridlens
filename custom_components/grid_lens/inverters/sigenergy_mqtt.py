"""Sigenergy driver — HA-entity-proxy transport over the ``sigenergy2mqtt`` bridge.

Clean-room implementation from ``INVERTER_HAL_SPEC.md`` §5.3 / §8. Instead of opening a
second Modbus master (which would contend with sigenergy2mqtt's own connection), this
driver drives the entities that bridge already publishes:

  Controls (writable):
    switch.sigen_0_plant_remote_ems                 Remote EMS master enable
    select.sigen_0_plant_remote_ems_control_mode    EMS mode (strings below)
    number.sigen_0_plant_max_charging_limit         charge-rate cap  (kW)
    number.sigen_0_plant_max_discharging_limit      discharge-rate cap (kW)
    number.sigen_0_plant_grid_max_export_limit      export cap (kW)

  Telemetry (read):
    sensor.sigen_0_plant_battery_soc            % (SOC)
    sensor.sigen_0_plant_battery_power          kW, >0 charging / <0 discharging
    sensor.sigen_0_total_pv_power               W (power units read from each entity)
    sensor.sigen_plant_grid_sensor_active_power kW, >0 import / <0 export
    sensor.sigen_0_general_load_power           kW
    sensor.sigen_plant_ess_rated_energy_capacity kWh
    sensor.sigen_0_plant_battery_soh            %

  Entity IDs above reflect the ``sigenergy2mqtt`` add-on's current naming (verified live
  2026-07-26). They previously carried a stray ``_2``/``_plant_ess_`` collision suffix left
  over from the old TypQxQ Sigenergy-Local-Modbus integration, which briefly coexisted with
  this bridge and claimed the "clean" entity_id first; that integration is gone now, so the
  IDs were reset to the bridge's own defaults.

Native values are kW (except where an entity's own unit says otherwise — telemetry
reads honour ``unit_of_measurement``); this driver converts to/from canonical watts.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

from homeassistant.core import HomeAssistant

from .base import BatteryAction, InverterController, InverterState, InverterStatus

_LOGGER = logging.getLogger(__name__)

# Exact option strings on select.sigen_0_plant_remote_ems_control_mode (verified live).
MODE_STANDBY = "Standby"
MODE_SELF_CONSUMPTION = "Maximum Self-consumption (Default)"
MODE_CHARGE_GRID = "Command Charging (Consume power from the grid first)"
MODE_CHARGE_PV = "Command Charging (Consume power from the PV first)"
MODE_DISCHARGE_PV = "Command Discharging (Output power from PV first)"
MODE_DISCHARGE_ESS = "Command Discharging (Output power from the battery first)"

# Fallback rate caps (kW) if the number entity does not expose a ``max`` attribute.
_DEFAULT_CHARGE_CAP_KW = 12.6
_DEFAULT_DISCHARGE_CAP_KW = 14.4

# Retries/delay for reading a write back before declaring it failed. These entities are
# proxied through the sigenergy2mqtt bridge, which can lag a beat before the new value is
# reflected in HA state — but a mismatch that survives these retries is real.
_VERIFY_RETRIES = 3
_VERIFY_DELAY_S = 1.0
# Toggling Remote EMS takes ~7-11 s to read back on the bridge, in EITHER direction —
# far longer than a number/select write. Enable observed 2026-10-16; disable observed
# 2026-12-18 at ~11 s on three successive deadman handbacks, each of which falsely
# logged "did not take effect" when it only waited the 3 s number/select budget.
_ENABLE_VERIFY_RETRIES = 20
# Entities the bridge only publishes while Remote EMS is on: they go unavailable the
# moment it's disabled and reappear some seconds AFTER the enable reads back. Observed
# 2026-12-18: mode select ~1 s after; charge limit at once, discharge limit 11 s after
# (05:09:19 → 05:09:30 UTC). Writing any of them before then was refused as "entity
# unavailable" and counted as a failed command.
_EMS_GATED_KEYS = ("mode", "charge_limit", "discharge_limit")
_GATED_APPEAR_RETRIES = 20

# Expected mode string per abstract action, for verify_mode(). DISCHARGE isn't listed —
# it depends on ``discharge_mode_pv_first`` (instance config), so it's resolved from
# ``self._discharge_mode`` instead. IDLE/CHARGE/SELF_USE are fixed regardless of config.
_ACTION_MODES = {
    BatteryAction.IDLE: MODE_STANDBY,
    BatteryAction.CHARGE: MODE_CHARGE_PV,
    BatteryAction.SELF_USE: MODE_SELF_CONSUMPTION,
}

_DEFAULT_ENTITIES = {
    "enable": "switch.sigen_0_plant_remote_ems",
    "mode": "select.sigen_0_plant_remote_ems_control_mode",
    "charge_limit": "number.sigen_0_plant_max_charging_limit",
    "discharge_limit": "number.sigen_0_plant_max_discharging_limit",
    "export_limit": "number.sigen_0_plant_grid_max_export_limit",
    "backup_reserve": "number.sigen_0_plant_ess_backup_soc",
    "discharge_floor": "number.sigen_0_plant_ess_discharge_cut_off_soc",
    "soc": "sensor.sigen_0_plant_battery_soc",
    "battery_power": "sensor.sigen_0_plant_battery_power",
    "pv_power": "sensor.sigen_0_total_pv_power",
    "grid_power": "sensor.sigen_plant_grid_sensor_active_power",
    "load_power": "sensor.sigen_0_general_load_power",
    "capacity": "sensor.sigen_plant_ess_rated_energy_capacity",
    "soh": "sensor.sigen_0_plant_battery_soh",
}


class SigenergyMqttController(InverterController):
    """Sigenergy plant control via the sigenergy2mqtt entity surface."""

    brand = "Sigenergy"
    supports_battery_control = True
    supports_curtailment = True

    def __init__(
        self,
        hass: HomeAssistant,
        entities: Optional[dict[str, str]] = None,
        *,
        max_export_kw: Optional[float] = None,
        discharge_mode_pv_first: bool = False,
    ) -> None:
        """Args:
        hass: Home Assistant instance.
        entities: Override map (see ``_DEFAULT_ENTITIES``); missing keys use defaults.
        max_export_kw: DNSP export cap applied to force_discharge (None = no extra cap).
        discharge_mode_pv_first: prefer PV-first discharge (mode 5) over battery-first (6).
        """
        self.hass = hass
        self._e = {**_DEFAULT_ENTITIES, **(entities or {})}
        self._max_export_kw = max_export_kw
        self._discharge_mode = (
            MODE_DISCHARGE_PV if discharge_mode_pv_first else MODE_DISCHARGE_ESS
        )
        # Remember the user's export-limit setpoint so curtail()/restore() is reversible.
        self._saved_export_kw: Optional[float] = None

    # ------------------------------------------------------------------ lifecycle
    async def connect(self) -> bool:
        # "Connected" == the bridge is publishing the control + SOC surface.
        for key in ("mode", "enable", "soc"):
            if self._state(self._e[key]) is None:
                _LOGGER.warning("Sigenergy entity %s unavailable", self._e[key])
                return False
        return True

    async def disconnect(self) -> None:
        return  # entity proxy holds no connection

    def is_ready(self) -> bool:
        # The bridge publishes its entities ~45-60 s after HA starts (they sit
        # unavailable/unknown until then — observed 2026-12-18 on every restart). Not
        # "mode": that select only exists while Remote EMS is on, so it's legitimately
        # absent whenever native EMS has control.
        return all(
            self._state(self._e[key]) is not None
            for key in ("enable", "soc", "discharge_floor")
        )

    async def get_status(self) -> InverterState:
        soc = self._float(self._e["soc"])
        running = self._state(self._e["mode"])
        status = InverterStatus.ONLINE if running is not None else InverterStatus.OFFLINE

        cap_kwh = self._float(self._e["capacity"])
        state = InverterState(
            status=status,
            is_curtailed=self._saved_export_kw is not None,
            soc_pct=soc,
            battery_power_w=self._power_w(self._e["battery_power"]),  # charge+
            battery_capacity_wh=(cap_kwh * 1000.0) if cap_kwh is not None else None,
            soh_pct=self._float(self._e["soh"]),
            pv_power_w=self._power_w(self._e["pv_power"]),
            grid_power_w=self._power_w(self._e["grid_power"]),  # import+
            load_power_w=self._power_w(self._e["load_power"]),
        )
        state.extra["ems_mode"] = running
        return state

    # ---------------------------------------------------------------- dispatch
    async def force_charge(self, power_w: float) -> bool:
        """Charge PV-first (mode 4). Rate cap is set before the mode commits.

        CHARGE_PV supplements PV with grid as needed; CHARGE_GRID (mode 3) would
        suppress solar entirely, so we never use it here (spec §6.2).
        """
        target_kw = self._clamp(power_w / 1000.0, self._e["charge_limit"], _DEFAULT_CHARGE_CAP_KW)
        if not await self._set_number(self._e["charge_limit"], target_kw):
            return False
        if not await self._enable_ems():
            return False
        ok = await self._set_mode(MODE_CHARGE_PV)
        if ok:
            _LOGGER.info("Sigenergy FORCE CHARGE (PV-first) @ %.2f kW", target_kw)
        return ok

    async def force_discharge(self, power_w: float) -> bool:
        """Discharge to grid, clamped to the DNSP export cap (spec §6.3)."""
        target_kw = power_w / 1000.0
        if self._max_export_kw is not None and target_kw > self._max_export_kw:
            _LOGGER.info(
                "Force discharge %.2f kW exceeds export cap %.2f kW — clamping",
                target_kw,
                self._max_export_kw,
            )
            target_kw = self._max_export_kw
        target_kw = self._clamp(target_kw, self._e["discharge_limit"], _DEFAULT_DISCHARGE_CAP_KW)
        if not await self._set_number(self._e["discharge_limit"], target_kw):
            return False
        if not await self._enable_ems():
            return False
        ok = await self._set_mode(self._discharge_mode)
        if ok:
            _LOGGER.info("Sigenergy FORCE DISCHARGE (%s) @ %.2f kW", self._discharge_mode, target_kw)
        return ok

    async def set_idle(self) -> bool:
        """Hold SOC via STANDBY (mode 1). Prevents firmware grid-charging to backup SOC."""
        if not await self._enable_ems():
            return False
        ok = await self._set_mode(MODE_STANDBY)
        return await self._reset_rate_limits() and ok

    async def set_self_consumption_mode(self) -> bool:
        if not await self._enable_ems():
            return False
        ok = await self._set_mode(MODE_SELF_CONSUMPTION)
        return await self._reset_rate_limits() and ok

    async def restore_normal(self) -> bool:
        """Deadman handback: restore export limit, then disable Remote EMS so the
        Sigenergy native/VPP scheduler resumes control."""
        ok = True
        if self._saved_export_kw is not None:
            ok = await self.restore() and ok
        # A previous force_charge/force_discharge leaves the plant's rate caps at the
        # last commanded (possibly tapered) value. Those caps are hard Modbus ceilings
        # that apply regardless of EMS mode, so leaving them low would silently throttle
        # native/self-consumption charging and discharging after handback.
        ok = await self._reset_rate_limits() and ok
        # Park the mode select on self-consumption BEFORE disabling the master enable.
        # The bridge only exposes the select while Remote EMS is on, and the plant
        # remembers it: left on a forced mode, the next enable (e.g. our own first tick
        # after an HA restart) resumes that forced mode — now with the rate caps just
        # reset to max above. Found 2026-10-16: a stale "Command Charging (PV first)"
        # resumed at 12.6 kW after a restart and imported ~10 kW. Best-effort: a failure
        # here must not block the handback itself.
        mode = self._state(self._e["mode"])
        if mode is not None and mode.state != MODE_SELF_CONSUMPTION:
            if not await self._set_mode(MODE_SELF_CONSUMPTION):
                _LOGGER.warning("Could not park Remote EMS mode on self-consumption before handback")
        # Disabling the master enable hands control back to native EMS.
        ok = await self._switch(self._e["enable"], turn_on=False) and ok
        _LOGGER.info("Sigenergy Remote EMS disabled; native control restored")
        return ok

    async def verify_mode(self, action: BatteryAction) -> Optional[bool]:
        """Compare the live ``select.*_remote_ems_control_mode`` state against what
        ``action`` should have commanded. Used by the guardrail to catch a command
        that silently didn't land (e.g. lost across an MQTT bridge reconnect)."""
        expected = (
            self._discharge_mode if action == BatteryAction.DISCHARGE else _ACTION_MODES.get(action)
        )
        if expected is None:
            return None
        running = self._state(self._e["mode"])
        if running is None:
            return None
        return running.state == expected

    async def _reset_rate_limits(self) -> bool:
        """Restore charge/discharge rate caps to rated max — force_charge/force_discharge
        lower them as a side effect and nothing else raises them back on mode exit."""
        charge_cap = self._clamp(_DEFAULT_CHARGE_CAP_KW, self._e["charge_limit"], _DEFAULT_CHARGE_CAP_KW)
        discharge_cap = self._clamp(
            _DEFAULT_DISCHARGE_CAP_KW, self._e["discharge_limit"], _DEFAULT_DISCHARGE_CAP_KW
        )
        ok = await self._set_number(self._e["charge_limit"], charge_cap)
        return await self._set_number(self._e["discharge_limit"], discharge_cap) and ok

    # ---------------------------------------------------------------- curtailment
    async def curtail(
        self,
        home_load_w: Optional[float] = None,
        rated_capacity_w: Optional[float] = None,
    ) -> bool:
        """Zero-export (or load-following) via the grid export-limit setpoint."""
        if self._saved_export_kw is None:
            self._saved_export_kw = self._float(self._e["export_limit"])
        limit_kw = 0.0 if home_load_w is None else max(0.0, home_load_w / 1000.0)
        ok = await self._set_number(self._e["export_limit"], limit_kw)
        if ok:
            _LOGGER.info("Sigenergy export curtailed to %.2f kW", limit_kw)
        return ok

    async def restore(self) -> bool:
        restore_kw = self._saved_export_kw if self._saved_export_kw is not None else None
        if restore_kw is None:
            return True
        ok = await self._set_number(self._e["export_limit"], restore_kw)
        if ok:
            self._saved_export_kw = None
            _LOGGER.info("Sigenergy export limit restored to %.2f kW", restore_kw)
        return ok

    # ------------------------------------------------------- safety hooks
    async def get_backup_reserve(self) -> Optional[float]:
        return self._float(self._e["backup_reserve"])

    async def set_backup_reserve(self, soc_pct: float) -> bool:
        return await self._set_number(self._e["backup_reserve"], max(0.0, min(100.0, soc_pct)))

    async def get_discharge_floor(self) -> Optional[float]:
        return self._float(self._e["discharge_floor"])

    async def set_discharge_floor(self, soc_pct: float) -> bool:
        """Hardware discharge cut-off — the inverter stops discharging at this SOC
        even if HA crashes while in a forced-discharge mode."""
        return await self._set_number(self._e["discharge_floor"], max(0.0, min(100.0, soc_pct)))

    # --------------------------------------------------------------------- I/O
    async def _enable_ems(self) -> bool:
        st = self._state(self._e["enable"])
        if st is not None and st.state == "on":
            return True
        if await self._call(
            "switch", "turn_on", self._e["enable"], {}, retries=_ENABLE_VERIFY_RETRIES
        ):
            # Give the EMS-gated entities a moment to appear so the caller's very next
            # _set_mode()/_reset_rate_limits() isn't refused. Not fatal if they don't:
            # those writes report it themselves.
            for _ in range(_GATED_APPEAR_RETRIES):
                if all(self._state(self._e[k]) is not None for k in _EMS_GATED_KEYS):
                    break
                await asyncio.sleep(_VERIFY_DELAY_S)
            return True
        # The enable didn't read back, but it may still land late — and an enable that
        # lands after we've given up resumes whatever mode the plant last remembered,
        # with nothing following up to set the mode we wanted. Undo it so a late enable
        # can't run ungoverned; the next tick retries from a known (native) state.
        _LOGGER.warning("Remote EMS enable unconfirmed — issuing turn_off so a late enable can't run a stale mode")
        await self._switch(self._e["enable"], turn_on=False)
        return False

    async def _set_mode(self, option: str) -> bool:
        return await self._call(
            "select", "select_option", self._e["mode"], {"option": option}
        )

    async def _set_number(self, entity_id: str, value: float) -> bool:
        return await self._call(
            "number", "set_value", entity_id, {"value": round(value, 2)}
        )

    async def _switch(self, entity_id: str, *, turn_on: bool) -> bool:
        retries = _ENABLE_VERIFY_RETRIES if entity_id == self._e["enable"] else _VERIFY_RETRIES
        return await self._call(
            "switch", "turn_on" if turn_on else "turn_off", entity_id, {}, retries=retries
        )

    async def _call(
        self, domain: str, service: str, entity_id: str, data: dict,
        *, retries: int = _VERIFY_RETRIES,
    ) -> bool:
        if self._state(entity_id) is None:
            _LOGGER.error(
                "Sigenergy %s.%s on %s refused: entity unavailable", domain, service, entity_id
            )
            return False
        try:
            await self.hass.services.async_call(
                domain,
                service,
                {"entity_id": entity_id, **data},
                blocking=True,
            )
        except Exception as err:  # noqa: BLE001 — control write must never crash the loop
            _LOGGER.error("Sigenergy %s.%s on %s failed: %s", domain, service, entity_id, err)
            return False

        for attempt in range(retries):
            if self._write_applied(domain, service, entity_id, data):
                return True
            if attempt < retries - 1:
                await asyncio.sleep(_VERIFY_DELAY_S)

        # A clean services.async_call return is NOT proof the command reached the hardware:
        # HA's service helper can decline a call silently (e.g. the target entity was briefly
        # `unavailable` mid-reconnect) and just log a WARNING rather than raise — which is
        # exactly what let the Sigenergy inverter sit stuck on a stale "Command Discharging"
        # mode for 24h+ on 2026-10-02, discharging into a price spike, with zero ERROR in the
        # log and every tick still reporting success up the stack (see
        # GRIDLENS_CHECKLIST.md). Read the entity back and only trust a write that actually
        # landed.
        _LOGGER.error(
            "Sigenergy %s.%s on %s did not take effect after %d attempt(s) (state now: %s) —"
            " hardware may be out of sync with the plan",
            domain,
            service,
            entity_id,
            retries,
            getattr(self.hass.states.get(entity_id), "state", "missing"),
        )
        return False

    def _write_applied(self, domain: str, service: str, entity_id: str, data: dict) -> bool:
        """Read ``entity_id`` back and confirm a just-issued write actually landed."""
        st = self._state(entity_id)
        if st is None:
            return False
        if domain == "select":
            return st.state == data.get("option")
        if domain == "number":
            try:
                return abs(float(st.state) - float(data["value"])) < 0.05
            except (TypeError, ValueError):
                return False
        if domain == "switch":
            return st.state == ("on" if service == "turn_on" else "off")
        return True

    # ----------------------------------------------------------------- read utils
    def _state(self, entity_id: str):
        st = self.hass.states.get(entity_id)
        if st is None or st.state in ("unknown", "unavailable", None):
            return None
        return st

    def _float(self, entity_id: str) -> Optional[float]:
        st = self._state(entity_id)
        if st is None:
            return None
        try:
            return float(st.state)
        except (TypeError, ValueError):
            return None

    def _clamp(self, value_kw: float, entity_id: str, fallback_max: float) -> float:
        st = self.hass.states.get(entity_id)
        cap = fallback_max
        if st is not None:
            try:
                cap = float(st.attributes.get("max", fallback_max))
            except (TypeError, ValueError):
                pass
        return max(0.0, min(value_kw, cap))

    # Power sensor unit -> watts multiplier. A missing/unknown unit falls back to kW, the
    # bridge's documented native unit.
    _POWER_UNIT_TO_W = {"w": 1.0, "kw": 1000.0, "mw": 1_000_000.0}

    def _power_w(self, entity_id: str) -> Optional[float]:
        """Read a power sensor as canonical watts, honouring its ``unit_of_measurement``
        rather than assuming kW. Found 2026-10-16: ``sensor.sigen_0_total_pv_power``
        reports **W** while its siblings report kW, so a blanket kW→W conversion read
        ~3.8 kW of PV as ~3.8 MW — silently defeating the executor's live-shortfall
        solar-forecast check, which then grid-charged ~1–2 kW to cover a PV miss."""
        value = self._float(entity_id)
        if value is None:
            return None
        st = self._state(entity_id)
        unit = str(st.attributes.get("unit_of_measurement") or "").strip().lower() if st else ""
        return value * self._POWER_UNIT_TO_W.get(unit, 1000.0)
