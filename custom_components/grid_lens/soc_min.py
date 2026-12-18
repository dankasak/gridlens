"""Long-term minimum SOC for an SOC-tracked deferrable device — "try to stay above 50%".

For a device with a battery big enough that it doesn't need charging every day (an EV),
the usual daily-kWh target (14-day average, scaled by Daily Target) makes the optimiser
plan a charge every day whether the car needs it or not. With a minimum set, the device
instead has:

  * its SOC tracked across the WHOLE planning horizon, with a forecast driving draw:
    learned from the car's own SOC history (drain_profile_from_history — how much and
    at what hours it is actually driven); without usable history, the raw 14-day
    average charge energy spread over the schedule's away slots
    (battery_optimizer._soc_min_drain);
  * a SOFT floor "SOC >= minimum" on every slot — from now if it's at/above the minimum,
    after a 24 h recovery grace if it's already below. So the plan charges ahead of a
    forecast dip, and otherwise waits for the cheapest/sunniest slots it can see;
  * one shortfall variable per device (the worst dip), costing ``value`` $/kWh (per kWh
    bought at the plug). Above that import price it's cheaper to let the car dip than to
    buy (e.g. an Amber price spike) — the owner's choice, 2026-12-18;
  * otherwise surplus only: the LP's bonus energy up to the Max SOC ceiling.

Not modelled: driving beyond the ~36 h horizon, public charging (it lowers the 14-day
average the draw is based on), and day-to-day variation in driving.

An active ad-hoc charge target (charge_target.py) or Today Boost on the device is a more
specific request and wins outright while it is live. The LP half lives in
battery_optimizer._lp_scipy (``soc_min_percent`` / ``soc_min_value`` / ``soc_min_slot``);
this module is the pure storage shape, no HA imports (tests/test_soc_min_store.py).
"""
from __future__ import annotations

DEFAULT_VALUE = 0.50   # $/kWh — cost of ending the window 1 kWh short of the minimum
MAX_VALUE = 5.00
WINDOW_HOURS = 24.0    # rolling recovery deadline


def _entry(data: dict, sensor_id: str) -> dict:
    raw = (data or {}).get(sensor_id)
    return raw if isinstance(raw, dict) else {}


def read_percent(data: dict, sensor_id: str) -> float:
    """The device's minimum SOC %, 0 = off."""
    try:
        pct = float(_entry(data, sensor_id).get("percent", 0.0))
    except (TypeError, ValueError):
        return 0.0
    return min(100.0, max(0.0, pct))


def read_value(data: dict, sensor_id: str) -> float:
    """$/kWh shortfall cost; DEFAULT_VALUE when unset or unreadable."""
    try:
        val = float(_entry(data, sensor_id).get("value", DEFAULT_VALUE))
    except (TypeError, ValueError):
        return DEFAULT_VALUE
    return min(MAX_VALUE, max(0.0, val))


def write(data: dict, sensor_id: str, *, percent: float | None = None,
          value: float | None = None) -> dict:
    """A new data dict with the given field(s) set. Raises ValueError (nothing changed)."""
    if not sensor_id:
        raise ValueError("sensor_id required")
    entry = dict(_entry(data, sensor_id))
    if percent is not None:
        percent = float(percent)
        if not 0.0 <= percent <= 100.0:
            raise ValueError("percent must be between 0 and 100")
        entry["percent"] = percent
    if value is not None:
        value = float(value)
        if not 0.0 <= value <= MAX_VALUE:
            raise ValueError(f"value must be between 0 and {MAX_VALUE:g} $/kWh")
        entry["value"] = value
    return {**(data or {}), sensor_id: entry}


def window_slots(slot_minutes: int, horizon_slots: int) -> int:
    """The rolling recovery window in horizon slots, capped at the horizon."""
    slots = int(round(WINDOW_HOURS * 60.0 / max(1, int(slot_minutes))))
    return max(1, min(int(horizon_slots), slots))


# --------------------------------------------------------------- learned driving profile
HISTORY_DAYS = 14
MIN_HISTORY_DAYS = 3.0     # less than this → not enough to learn from; fall back
MAX_STEP_DROP_PCT = 40.0   # a single reading-to-reading drop beyond this is a sensor glitch


def drain_profile_from_history(readings, now_local=None) -> tuple[list[float], float] | None:
    """Average SOC drop (percentage points) per local hour of day, learned from the
    device's own SOC history — when and how much it is actually driven.

    ``readings``: chronological ``(local_datetime, percent_or_None)``; None marks an
    unavailable/unknown reading, which breaks the chain (a drop across a gap of
    unknown state is not attributed to anything). Each fall from one valid reading to
    the next is credited to the hour of the LATER reading — when it was observed.
    Rises (charging) are ignored. A single step falling more than MAX_STEP_DROP_PCT is
    treated as a glitch (a 0 reported while the car's API is asleep), not driving.

    Returns ``(hod_pct[24], days_covered)`` — hod_pct[h] is the average drop in hour h
    per day of history — or None when the history spans under MIN_HISTORY_DAYS.

    Compared with the charge-energy average this replaces, it measures driving itself:
    no charger losses, no energy added elsewhere (public charging), and real timing
    rather than "whenever the painted schedule says the car is away". Measured on the
    dev rig 2026-12-18: 8.8 %/day, mostly 13:00–17:00, vs ~12.6 %/day spread over
    15:00–21:00 from the old method.
    """
    pts = [(t, p) for t, p in readings]
    valid_times = [t for t, p in pts if p is not None]
    if len(valid_times) < 2:
        return None
    end = now_local or valid_times[-1]
    days = (end - valid_times[0]).total_seconds() / 86400.0
    if days < MIN_HISTORY_DAYS:
        return None
    hod = [0.0] * 24
    prev = None
    for t, p in pts:
        if p is None:
            prev = None
            continue
        if prev is not None and p < prev:
            step = prev - p
            if step <= MAX_STEP_DROP_PCT:
                hod[t.hour] += step
        prev = p
    return [v / days for v in hod], days


def drain_slots(hod_pct, capacity_kwh: float, slot_starts_local, slot_minutes: int,
                eta: float = 1.0) -> list[float]:
    """Per-slot battery-side kWh draw for the LP from an hour-of-day % profile."""
    frac = max(1, int(slot_minutes)) / 60.0
    return [
        max(0.0, hod_pct[t.hour]) / 100.0 * capacity_kwh * frac
        for t in slot_starts_local
    ]
