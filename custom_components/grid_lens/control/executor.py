"""ScheduleExecutor — turns an optimizer dispatch plan into battery commands (spec §4).

The optimizer produces a **plan**: a time-ordered list of ``DispatchInterval`` s. This
executor ticks on interval boundaries, looks up the interval covering *now*, and issues
the corresponding :class:`BatteryController` command. It owns three responsibilities:

* **Transition economy** — self-consumption is only (re)issued on transition, or when a
  live mode readback (``BatteryController.verify_applied``) shows the hardware drifted
  from what was applied (e.g. a transport reconnect clobbered the mode write); active
  modes (charge/discharge/idle) are re-issued each tick so the guardrail's auto-expiry
  stays armed and power tracks the plan.
* **Watchdog** — if the plan goes stale (the optimizer stopped refreshing it), revert to
  native control once and stay degraded until a fresh plan arrives.
* **Deadman** — :meth:`stop` (and unload) calls ``restore_normal`` so turning the system
  off always hands the battery back to native/VPP control.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Optional

from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_track_time_change
from homeassistant.util import dt as dt_util

from ..dispatch_realism import (
    EXPORT_MIN_FRACTION,
    EXPORT_MIN_W,
    GRID_CHARGE_MIN_FRACTION,
    GRID_CHARGE_MIN_W,
)
from ..inverters.base import BatteryAction
from .battery_controller import BatteryController

_LOGGER = logging.getLogger(__name__)

# Consecutive failed-to-apply ticks before raising a persistent notification. 2, not 1: a
# single missed tick can be a one-off transport blip (see auto-expiry's 2-interval grace
# above) and shouldn't page anyone — but the same command failing twice in a row means the
# plan and the hardware have genuinely diverged, which is exactly what sat undetected for
# 24h+ on 2026-10-02 (battery discharging into a price spike while every tick reported
# success). See `_call()`/`_write_applied()` in inverters/sigenergy_mqtt.py for the write
# verification this counts failures of.
_APPLY_FAILURE_NOTIFY_THRESHOLD = 2
_APPLY_FAILURE_NOTIFICATION_ID = "grid_lens_battery_control_apply_failure"
# How long a tick waits out a driver whose transport isn't up yet (driver.is_ready()
# False) before falling through to the normal apply → failure → alert path. Covers the
# post-restart window where the sigenergy2mqtt bridge publishes its entities ~45-60 s
# after HA starts (2026-12-18: first tick at +53 s hit "entity unavailable" and logged a
# bogus "Battery command failed to apply"). Bounded so a bridge that has genuinely died
# still raises the 2026-10-02 "not responding" alert rather than waiting forever.
_NOT_READY_GRACE = timedelta(minutes=10)
# Re-check cadence while waiting, so control resumes within seconds of the transport
# appearing rather than at the next 5-minute boundary.
_NOT_READY_RECHECK_S = 15


@dataclass
class DispatchInterval:
    """One planned action starting at ``start`` (until the next interval's start).

    ``power_w`` is the *total* battery charge/discharge rate the plan allocated to this
    slot (used for display / the SOC trajectory). ``grid_charge_w`` is the portion of a
    CHARGE slot that the plan intends to source **from the grid** (import beyond house +
    deferrable load). It is 0 for solar-only charge slots and for non-charge slots.
    ``export_w`` is the portion of a DISCHARGE slot that the plan intends to sell **to the
    grid** (discharge beyond house + deferrable load). It is 0 for load-covering discharge
    slots and for non-discharge slots.

    The executor uses ``grid_charge_w`` — NOT ``power_w`` — to decide *how* to charge:

    * solar charge (``grid_charge_w`` immaterial — see ``_resolve_charge``): charge via
      self-consumption, which pulls the battery up from surplus PV at the hardware-max rate
      and **never imports grid to charge**. Commanding ``force_charge(power_w)`` here
      (PV-first at the full rate) would make the inverter import whenever instantaneous PV
      surplus < ``power_w`` — the 10 kW import-spike bug — and a *tiny* ``grid_charge_w``
      passed to ``force_charge`` would instead cap total charge power at that tiny value,
      throttling the solar charge and dumping surplus PV to a $0 export.
    * material grid charge (grid a real share of the slot): ``force_charge(grid_charge_w)``
      so the grid rate cap is the planned grid contribution, never the full charge rate.
    * grid charge during a genuinely FREE import slot (``import_rate`` ~0, e.g. GloBird
      ZEROHERO's free window): any above-floor grid contribution is force-charged at
      ``power_w`` (the full planned ceiling) regardless of its share of the slot — see
      ``_resolve_charge``. There's no cost risk in over-committing the ceiling when
      import is free, and skipping this would leave free energy unclaimed whenever solar
      covers most-but-not-all of a charge slot.

    ``import_rate`` is the slot's import price ($/kWh); ``None`` when unknown (treated as
    non-free, preserving the material-share behaviour above). ``export_rate`` is the
    slot's export price ($/kWh), same "None = unknown" convention; consumed by
    ``LoadControlManager``'s Greedy Consumption feature (a deferrable load's real-time
    "export is being wasted" condition), not by the battery executor itself.

    Symmetrically, ``export_w`` — NOT ``power_w`` — decides *how* to discharge (see
    ``_resolve_discharge``): a discharge that only covers house load gains nothing from
    forcing "battery first" mode — self-consumption already discharges to match load with
    no rate forced, so real-time load dipping below the plan's slot-average discharge can
    never spill into a $0 export. Only a discharge with a material export component forces
    the battery-first rate the plan actually wants to sell.
    """

    start: datetime
    action: BatteryAction
    power_w: float = 0.0
    grid_charge_w: float = 0.0
    export_w: float = 0.0
    import_rate: Optional[float] = None
    export_rate: Optional[float] = None
    # TOTAL planned grid export for the slot (W), from every source — surplus PV that
    # nothing absorbs as well as battery discharge. Distinct from ``export_w`` above,
    # which is only the *battery's* share of a DISCHARGE slot (and is 0 on a pure
    # solar-spill slot). Consumed by Greedy Consumption's forecast-surplus condition to
    # measure how much free energy the plan expects to throw away; the battery executor
    # never reads it.
    total_export_w: float = 0.0
    # Planned average power (W) for each configured deferrable device this slot, in the
    # same device order as CONF_DEFERRABLE_LOAD_SENSORS. Consumed by LoadControlManager to
    # decide each device's switch on/off (via its own ≥50%-of-max_kw threshold). The battery
    # executor never reads this; it's a parallel control channel for simple on/off loads.
    deferrable_w: list[float] = field(default_factory=list)
    # Battery SOC (%) the plan forecasts AT THE START of this slot, or None when the plan
    # doesn't carry one — every DispatchInterval built directly by a test, or by a caller
    # that predates this field, leaves it None. Consumed by
    # LoadControlManager._plan_battery_safe_rate_w so Greedy Consumption's forecast-surplus
    # condition can size its "safe to lend from the battery" rate against the plan's OWN
    # forecasted trajectory instead of only ever the CURRENT SOC (found 2026-09-24: a
    # genuine ~15 kWh afternoon export block sat completely unused because the live SOC
    # snapshot, taken during the battery's own morning charge, looked too depleted to lend
    # from — even though the plan's own trajectory showed the battery full and idle for
    # hours before the export even began). The battery executor never reads this.
    forecast_soc_percent: Optional[float] = None
    # Per-device opportunistic "bonus" draw (W) for this slot, from battery_optimizer's
    # ``bonus_value`` mechanism — the LP-native replacement for Greedy Consumption's old
    # forecast-surplus condition (#3), cut over 2026-11-01 (see GRIDLENS_CHECKLIST.md /
    # OPEN_ITEMS.md history). This is a SUBSET of ``deferrable_w`` for the same device, not
    # additional to it — the live solve already folds bonus into each device's planned
    # power, so ``deferrable_w[i]`` is what the device is actually commanded to draw and
    # ``bonus_w[i]`` is how much of that is the opportunistic portion, kept separately only
    # for observability (LoadControlManager republishes it as ``forecast_target_w`` /
    # ``forecast_free_kwh`` so the Load Control / Advisory / Power Flow cards' existing
    # "soaking forecast surplus" badge keeps working against the new engine unchanged).
    # Same device order as ``deferrable_w``; empty when no device opted in.
    bonus_w: list[float] = field(default_factory=list)


@dataclass
class _ExecStatus:
    enabled: bool = False
    degraded: bool = False
    last_tick: Optional[datetime] = None
    # None until the first command lands — the battery's real mode is unknown at start
    # (could be a leftover forced mode), so the first tick must always issue a command.
    applied_action: Optional[BatteryAction] = None
    applied_power_w: float = 0.0
    applied_at: Optional[datetime] = None  # timestamp of the last applied command
    plan_intervals: int = 0
    plan_updated_at: Optional[datetime] = None
    note: str = "not_started"
    consecutive_apply_failures: int = 0


class ScheduleExecutor:
    def __init__(
        self,
        hass: HomeAssistant,
        battery_controller: BatteryController,
        *,
        interval_minutes: int = 5,
        max_plan_age_minutes: float = 30.0,
    ) -> None:
        self.hass = hass
        self.bc = battery_controller
        self.interval_minutes = max(1, int(interval_minutes))
        self.max_plan_age = timedelta(minutes=max_plan_age_minutes)

        self._plan: Optional[list[DispatchInterval]] = None
        self._plan_updated_at: Optional[datetime] = None
        self._cancel_timer: Optional[Callable] = None
        self._status = _ExecStatus()
        self._not_ready_since: Optional[datetime] = None
        self._cancel_recheck: Optional[Callable] = None
        # Manual forced-action override (ControlManager.override_force) — when set,
        # _tick() commands this (action, power_w) pair every tick INSTEAD of consulting
        # the plan, until ControlManager clears it (user cancelled, or the override's own
        # duration expired). Re-issuing every tick — same cadence the automatic plan path
        # already relies on (see module docstring's "active modes ... re-issued each
        # tick") — is what keeps BatteryController's own auto-expiry timer (10 min
        # default) armed for the override's full, possibly much longer, chosen duration;
        # ControlManager never has to run a second timer of its own for that.
        self._forced_override: Optional[tuple[BatteryAction, float]] = None

    # ------------------------------------------------------------------ plan feed
    def set_plan(
        self, intervals: list[DispatchInterval], updated_at: Optional[datetime] = None
    ) -> None:
        """Install a fresh plan (called after each optimizer run). Clears degraded state."""
        self._plan = sorted(intervals, key=lambda i: i.start)
        self._plan_updated_at = updated_at or dt_util.now()
        self._status.plan_intervals = len(self._plan)
        self._status.plan_updated_at = self._plan_updated_at
        if self._status.degraded:
            _LOGGER.info("Fresh plan received — clearing degraded state")
        self._status.degraded = False

    def set_forced_override(self, override: Optional[tuple[BatteryAction, float]]) -> None:
        """Arm or clear a manual forced action (see ``_forced_override`` above). Takes
        effect on the next tick — pair with :meth:`apply_now` when the caller wants it
        to also take effect immediately rather than waiting for the next interval
        boundary (ControlManager.override_force/cancel_override)."""
        self._forced_override = override

    async def apply_now(self) -> None:
        """Run one tick immediately, outside the usual interval boundary. Used when
        ControlManager arms or clears a forced override on an executor that's already
        running — start() only ticks immediately on its own transition into "running",
        so a caller changing state while already running has to ask for this
        explicitly."""
        await self._tick()

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        if self._status.enabled:
            return
        # Fire on interval-aligned minutes (:00, :05, … for interval_minutes=5).
        minutes = list(range(0, 60, self.interval_minutes))
        self._cancel_timer = async_track_time_change(
            self.hass, self._tick, minute=minutes, second=0
        )
        self._status.enabled = True
        self._status.note = "running"
        _LOGGER.info("ScheduleExecutor started (interval=%dmin)", self.interval_minutes)
        await self._tick()  # act immediately rather than waiting for the next boundary

    async def stop(self, restore_normal: bool = True) -> None:
        if self._cancel_timer is not None:
            self._cancel_timer()
            self._cancel_timer = None
        self._cancel_pending_recheck()
        self._status.enabled = False
        self._status.note = "stopped"
        if self._status.consecutive_apply_failures >= _APPLY_FAILURE_NOTIFY_THRESHOLD:
            await self._dismiss_apply_failure_notice()
        self._status.consecutive_apply_failures = 0
        if restore_normal:
            await self.bc.restore_normal()  # deadman
            # None, not SELF_USE: native handback isn't the same real-world state as a
            # GridLens-commanded self-use (Remote EMS stays enabled for the latter), so the
            # next start() must always re-issue on its first tick rather than "hold".
            self._status.applied_action = None
            self._status.applied_power_w = 0.0

    # ------------------------------------------------------------------ core tick
    async def _tick(self, now: Optional[datetime] = None) -> None:
        now = now or dt_util.now()
        self._status.last_tick = now
        try:
            if not self.bc.driver_ready():
                if self._not_ready_since is None:
                    self._not_ready_since = now
                if now - self._not_ready_since < _NOT_READY_GRACE:
                    # Shown as "Waiting for inverter" — a non-OK state, not a success.
                    self._status.note = "waiting_for_inverter"
                    _LOGGER.info(
                        "Inverter control surface not available yet — retrying in %ds",
                        _NOT_READY_RECHECK_S,
                    )
                    self._schedule_recheck()
                    return
                # Grace exhausted: fall through so the write fails, counts and alerts.
            else:
                self._not_ready_since = None

            if self._forced_override is not None:
                # A manual override wins outright — the plan isn't even consulted (same
                # precedence FEATURES.md documents for the per-device Force On/Off/Auto
                # override). Always re-applied, skipping the self-use "don't re-spam"
                # transition economy below: that optimization exists to cut command
                # traffic for the common steady-state case, not to limit how often a
                # user's own explicit override gets reasserted.
                action, power_w = self._forced_override
                if await self._apply(action, power_w):
                    if self._status.consecutive_apply_failures >= _APPLY_FAILURE_NOTIFY_THRESHOLD:
                        await self._dismiss_apply_failure_notice()
                    self._status.consecutive_apply_failures = 0
                    self._status.applied_action = action
                    self._status.applied_power_w = power_w
                    self._status.applied_at = dt_util.now()
                    self._status.degraded = False
                    self._status.note = f"forced_{action.value}"
                else:
                    await self._record_apply_failure(action, power_w, forced=True)
                return

            if self._plan is None:
                self._status.note = "no_plan"
                return  # nothing to execute yet — leave the battery as-is

            if self._plan_is_stale(now):
                await self._enter_safe_state("plan stale")
                return

            action, power_w = self._desired(now)

            # Transition economy: don't re-spam self-consumption every tick — unless
            # the hardware has drifted from what we believe we applied (e.g. a
            # transport reconnect clobbered the mode write). verify_applied() returns
            # None when the driver can't tell; only an explicit False breaks the hold.
            if (
                action == BatteryAction.SELF_USE
                and self._status.applied_action == BatteryAction.SELF_USE
                and not self._status.degraded
            ):
                if await self.bc.verify_applied() is not False:
                    self._status.note = "holding_self_use"
                    return
                _LOGGER.warning(
                    "Self-use hold: hardware mode drifted from applied state — re-issuing"
                )

            if await self._apply(action, power_w):
                if self._status.consecutive_apply_failures >= _APPLY_FAILURE_NOTIFY_THRESHOLD:
                    await self._dismiss_apply_failure_notice()
                self._status.consecutive_apply_failures = 0
                self._status.applied_action = action
                self._status.applied_power_w = power_w
                self._status.applied_at = dt_util.now()
                self._status.degraded = False
                self._status.note = f"applied_{action.value}"
            else:
                await self._record_apply_failure(action, power_w, forced=False)
        except Exception as err:  # noqa: BLE001 — a bad tick must not kill the timer
            _LOGGER.error("ScheduleExecutor tick failed: %s", err)
            self._status.note = f"tick_error:{err}"

    def _schedule_recheck(self) -> None:
        # Imported here, not at module scope: only the not-ready path needs it.
        from homeassistant.helpers.event import async_call_later

        self._cancel_pending_recheck()

        async def _recheck(_now) -> None:
            self._cancel_recheck = None
            if self._status.enabled:
                await self._tick()

        self._cancel_recheck = async_call_later(self.hass, _NOT_READY_RECHECK_S, _recheck)

    def _cancel_pending_recheck(self) -> None:
        if self._cancel_recheck is not None:
            self._cancel_recheck()
            self._cancel_recheck = None

    async def _record_apply_failure(
        self, action: BatteryAction, power_w: float, *, forced: bool
    ) -> None:
        """Book-keep a False from :meth:`_apply`.

        Two very different things return False, and only one is a fault:

        * **Guardrail refusal** — BatteryController itself declined (SOC at/above the
          charge cutoff, or at/below the discharge floor) and fell back to
          self-consumption. The hardware is fine; there is simply nothing to do (e.g. a
          user's "force charge" override still running after the battery hit 100%).
          This must NOT count towards the "not responding" alert — on 2026-11-27 exactly
          that case raised "battery control not responding" and sent the owner off
          power-cycling a perfectly healthy inverter. The counter is left unchanged
          (neither bumped nor reset): a refusal proves nothing either way about whether
          the hardware is taking writes.
        * **Apply failure** — the driver didn't confirm the write. Counted, and alerted
          on after ``_APPLY_FAILURE_NOTIFY_THRESHOLD`` in a row (the 2026-10-02 gap).
        """
        prefix = "forced_" if forced else ""
        if getattr(self.bc, "last_call_refused", False):
            self._status.note = f"{prefix}refused_{action.value}"
            _LOGGER.info(
                "%s %s @ %.0fW not applied — declined by SOC guardrail (%s); holding "
                "self-consumption. Not a hardware fault.",
                "Forced battery override" if forced else "Planned battery command",
                action.value, power_w, getattr(self.bc, "last_refused_reason", None),
            )
            return
        self._status.consecutive_apply_failures += 1
        self._status.note = f"{prefix}apply_failed_{action.value}"
        _LOGGER.error(
            "%s (%s @ %.0fW) failed to apply (%d consecutive failure(s))",
            "Forced battery override command" if forced else "Battery command",
            action.value, power_w, self._status.consecutive_apply_failures,
        )
        if self._status.consecutive_apply_failures == _APPLY_FAILURE_NOTIFY_THRESHOLD:
            await self._raise_apply_failure_notice(action, power_w)

    async def _raise_apply_failure_notice(self, action: BatteryAction, power_w: float) -> None:
        """Surface repeated silent apply failures to the user — this is the gap that let
        the hardware discharge into a price spike for 24h+ on 2026-10-02 while every tick
        reported success; the plan was right, nothing told anyone the hardware had stopped
        listening."""
        try:
            await self.hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "notification_id": _APPLY_FAILURE_NOTIFICATION_ID,
                    "title": "Grid Lens: battery control not responding",
                    "message": (
                        f"{self._status.consecutive_apply_failures} attempts in a row to "
                        f"command the battery ({action.value} @ {power_w:.0f}W) did not take "
                        "effect on the inverter. The hardware may no longer be following the "
                        "plan. Check `ha core logs | grep grid_lens` for details "
                        "(the inverter driver logs under custom_components.grid_lens.inverters)."
                    ),
                },
                blocking=True,
            )
        except Exception as err:  # noqa: BLE001 — a failed notification must not break ticking
            _LOGGER.error("Failed to raise battery-control-failure notification: %s", err)

    async def _dismiss_apply_failure_notice(self) -> None:
        try:
            await self.hass.services.async_call(
                "persistent_notification",
                "dismiss",
                {"notification_id": _APPLY_FAILURE_NOTIFICATION_ID},
                blocking=True,
            )
        except Exception as err:  # noqa: BLE001 — a failed dismiss must not break ticking
            _LOGGER.debug("Could not dismiss battery-control-failure notification: %s", err)

    async def _apply(self, action: BatteryAction, power_w: float) -> bool:
        # Auto-expiry set to two intervals so a single missed tick doesn't drop the mode.
        duration = self.interval_minutes * 2
        if action == BatteryAction.CHARGE:
            return await self.bc.force_charge(power_w, duration)
        if action == BatteryAction.DISCHARGE:
            return await self.bc.force_discharge(power_w, duration)
        if action == BatteryAction.IDLE:
            return await self.bc.set_idle(duration)
        return await self.bc.set_self_consumption_mode()

    async def _enter_safe_state(self, reason: str) -> None:
        if self._status.degraded:
            return  # already handed back to native
        _LOGGER.warning("ScheduleExecutor entering safe state: %s", reason)
        await self.bc.restore_normal()
        self._status.degraded = True
        self._status.applied_action = None  # see stop(): handback isn't a commanded self-use
        self._status.applied_power_w = 0.0
        self._status.note = f"safe_state:{reason}"
        if self._status.consecutive_apply_failures >= _APPLY_FAILURE_NOTIFY_THRESHOLD:
            await self._dismiss_apply_failure_notice()
        self._status.consecutive_apply_failures = 0

    # ------------------------------------------------------------------ helpers
    def _plan_is_stale(self, now: datetime) -> bool:
        if self._plan_updated_at is None:
            return True
        return (now - self._plan_updated_at) > self.max_plan_age

    def _desired(self, now: datetime) -> tuple[BatteryAction, float]:
        """Return the *effective* (action, power) for the interval covering ``now``.

        No covering interval → safe self-consumption (a gap in an otherwise fresh plan).
        A CHARGE slot is resolved to its execution intent via :meth:`_resolve_charge`:
        solar-only charge becomes self-consumption; grid charge keeps CHARGE but with the
        grid contribution (not the full charge rate) as the commanded power.
        """
        current: Optional[DispatchInterval] = None
        for iv in self._plan or []:
            if iv.start <= now:
                current = iv
            else:
                break
        if current is None:
            return BatteryAction.SELF_USE, 0.0
        if current.action == BatteryAction.CHARGE:
            return self._resolve_charge(current)
        if current.action == BatteryAction.DISCHARGE:
            return self._resolve_discharge(current)
        return current.action, current.power_w

    # A CHARGE slot only runs as a grid-charge (force_charge) when the plan wants a
    # *material* amount of grid import: a real share of the slot (fraction) AND above an
    # absolute floor. Everything else is treated as solar charging and runs as Maximum
    # Self-consumption, which (a) resets the charge-rate cap to hardware max and (b) lets
    # the battery absorb ALL surplus PV.
    #
    # A tiny grid nibble (LP rounding, e.g. ~135 W on a 3.2 kW solar charge) must NOT
    # become a force_charge: force_charge sets the ESS max-charging-limit to the commanded
    # watts, and that limit caps TOTAL battery charge power — so charging at ~135 W would
    # throttle the solar charge and dump the surplus PV to a $0 export while the battery
    # sits half-empty. Self-consumption instead pulls the battery up from all surplus PV.
    # Single-sourced from dispatch_realism.py, which mirrors this materiality rule
    # for the (offline) plan-comparison LP — see that module's docstring for why the
    # rule itself is duplicated rather than shared while the threshold values aren't.
    _GRID_CHARGE_MIN_W = GRID_CHARGE_MIN_W
    _GRID_CHARGE_MIN_FRACTION = GRID_CHARGE_MIN_FRACTION
    # $/kWh — at/below this, the slot's import is genuinely free (GloBird-style windows).
    _FREE_RATE_EPS = 1e-6

    def _resolve_charge(self, iv: DispatchInterval) -> tuple[BatteryAction, float]:
        """Split a CHARGE slot into its real execution intent.

        * genuinely free import (``import_rate`` ~0): any above-floor grid contribution
          is force-charged at the slot's FULL planned ceiling (``power_w``), not just the
          grid share. Safe specifically because the slot is free — PV-first mode still
          draws solar first, grid only fills whatever solar doesn't cover, and the
          ceiling is never higher than the plan's own target — so, unlike the priced
          case below, solar is never throttled by an undersized ceiling.
        * material grid contribution at a priced rate (e.g. the evening pre-peak grid
          top-up) → genuine grid charge: force-charge at the *grid* watts only, so a real
          cost is never paid for more than the plan intends.
        * otherwise → solar charge: run self-consumption so the battery fills from PV
          surplus at the hardware-max rate and the inverter never imports grid to charge it.
        """
        grid_w = iv.grid_charge_w
        if grid_w <= self._GRID_CHARGE_MIN_W:
            return BatteryAction.SELF_USE, 0.0
        if iv.import_rate is not None and iv.import_rate <= self._FREE_RATE_EPS:
            return BatteryAction.CHARGE, iv.power_w
        if grid_w >= self._GRID_CHARGE_MIN_FRACTION * max(iv.power_w, 0.0):
            return BatteryAction.CHARGE, grid_w
        return BatteryAction.SELF_USE, 0.0

    # A DISCHARGE slot only runs as a forced "battery first" discharge when the plan wants
    # a *material* amount of export: a real share of the slot (fraction) AND above an
    # absolute floor. Everything else is treated as load-covering discharge and runs as
    # self-consumption, which discharges to match load exactly with no rate forced —
    # unless the slot's import is genuinely free, in which case it goes IDLE instead (see
    # ``_resolve_discharge``): self-consumption is price-blind, so on a day where actual
    # solar undershoots the forecast (cloud) it would otherwise drain the battery to cover
    # load that equally-free grid import could have served for nothing.
    #
    # force_discharge sets the ESS max-discharging-limit to the commanded watts and selects
    # "battery first" mode, which drives discharge *toward* that setpoint — if real-time
    # load falls below the plan's slot-average discharge, the excess spills to a $0 export
    # (the discharge-side twin of the charge/grid-charge import-spike bug). A tiny LP
    # discharge nibble (e.g. ~135 W to cover overnight load) must NOT become a
    # force_discharge for the same reason a tiny grid nibble must not become a force_charge.
    _EXPORT_MIN_W = EXPORT_MIN_W
    _EXPORT_MIN_FRACTION = EXPORT_MIN_FRACTION

    def _resolve_discharge(self, iv: DispatchInterval) -> tuple[BatteryAction, float]:
        """Split a DISCHARGE slot into its real execution intent.

        * material export (e.g. the paid evening peak) -> genuine forced discharge at the
          slot's full planned rate, battery-first.
        * load-covering discharge during a genuinely FREE import slot (``import_rate`` ~0,
          e.g. a GloBird ZEROHERO free window) -> IDLE, not self-consumption. Self-consumption
          discharges to match whatever live load/solar gap exists with no awareness of price,
          so on a day where actual solar undershoots the forecast (cloud) it drains the
          battery to cover load that could have been served by equally-free grid import
          instead. IDLE holds SOC and lets the shortfall fall through to import — mirrors the
          free-price branch in ``_resolve_charge``.
        * otherwise -> load-covering discharge at a priced rate: run self-consumption so the
          battery meets house load exactly and the inverter never forces a rate that could
          spill into a $0 export.
        """
        export_w = iv.export_w
        if export_w > self._EXPORT_MIN_W and export_w >= self._EXPORT_MIN_FRACTION * max(iv.power_w, 0.0):
            return BatteryAction.DISCHARGE, iv.power_w
        if iv.import_rate is not None and iv.import_rate <= self._FREE_RATE_EPS:
            return BatteryAction.IDLE, 0.0
        return BatteryAction.SELF_USE, 0.0

    def status(self) -> dict:
        s = self._status
        return {
            "enabled": s.enabled,
            "degraded": s.degraded,
            "note": s.note,
            "applied_action": s.applied_action.value if s.applied_action else "unknown",
            "applied_power_w": s.applied_power_w,
            "applied_at": s.applied_at.isoformat() if s.applied_at else None,
            "plan_intervals": s.plan_intervals,
            "plan_updated_at": s.plan_updated_at.isoformat() if s.plan_updated_at else None,
            "last_tick": s.last_tick.isoformat() if s.last_tick else None,
            "interval_minutes": self.interval_minutes,
            "consecutive_apply_failures": s.consecutive_apply_failures,
            "forced_override": (
                {"action": self._forced_override[0].value, "power_w": self._forced_override[1]}
                if self._forced_override is not None else None
            ),
        }
