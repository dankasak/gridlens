"""Per-device run mode and daily run-hours target for deferrable loads — pure logic,
zero HA imports (same offline-testable convention as schedule_grid.py).

Two independent settings per device, keyed by the device's energy sensor_id (the same
join key as the schedule and override stores):

- ``mode``: ``"optimise"`` (default) — the painted weekly schedule means *allowed*
  hours and the LP picks when to run inside them. ``"always"`` — the painted schedule
  means *must run*: on for every painted half-hour, off for every unpainted one, no
  price or battery decision at all (the pool-pump timer use-case). The LP treats the
  device as a fixed load it plans around; live control follows the grid directly.
  An ``"always"`` device with no painted schedule falls back to optimise behaviour —
  "always run in nothing" and "always run 24/7" are both wrong guesses, and the
  schedule card says so.
- ``hours``: daily run-time target in hours (0 = off, use the kWh history as before).
  Replaces the 14-day kWh average as the device's daily baseline with
  ``hours × max_kw``; what's already run today is measured from the control entity's
  real on-time, not from energy, so a pump drawing less than its rated max kW still
  runs the asked-for hours. Ignored in ``"always"`` mode (the painted grid IS the
  run time).

Storage shape: ``{sensor_id: {"mode": "optimise"|"always", "hours": float}}``.
"""
from __future__ import annotations

MODE_OPTIMISE = "optimise"
MODE_ALWAYS = "always"
MODES = (MODE_OPTIMISE, MODE_ALWAYS)
DEFAULT_MODE = MODE_OPTIMISE

LABELS = {
    MODE_OPTIMISE: "Optimise within schedule",
    MODE_ALWAYS: "Always run in schedule",
}
VALUES_BY_LABEL = {v: k for k, v in LABELS.items()}

MAX_HOURS = 24.0


def _entry(data: dict, sensor_id: str) -> dict:
    e = (data or {}).get(sensor_id)
    return e if isinstance(e, dict) else {}


def read_mode(data: dict, sensor_id: str) -> str:
    mode = _entry(data, sensor_id).get("mode")
    return mode if mode in MODES else DEFAULT_MODE


def read_hours(data: dict, sensor_id: str) -> float:
    try:
        hours = float(_entry(data, sensor_id).get("hours") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return min(MAX_HOURS, max(0.0, hours))


def write(data: dict, sensor_id: str, *, mode: str | None = None,
          hours: float | None = None) -> dict:
    """Return a new store dict with sensor_id's mode and/or hours set. Raises
    ValueError on an unknown mode or out-of-range hours — never persists one."""
    out = dict(data or {})
    entry = dict(_entry(out, sensor_id))
    if mode is not None:
        if mode not in MODES:
            raise ValueError(f"unknown run mode {mode!r}")
        entry["mode"] = mode
    if hours is not None:
        hours = float(hours)
        if not 0.0 <= hours <= MAX_HOURS:
            raise ValueError(f"hours must be between 0 and {MAX_HOURS:g}")
        entry["hours"] = hours
    if entry.get("mode", DEFAULT_MODE) == DEFAULT_MODE and not entry.get("hours"):
        out.pop(sensor_id, None)  # back to defaults — keep the store tidy
    else:
        out[sensor_id] = entry
    return out


def hours_target_kwh(hours: float, max_kw: float) -> float:
    """Daily kWh the LP should plan for an hours target: the device at its rated draw
    for ``hours``. The LP's per-slot cap is also max_kw × dt, so this plans exactly
    ``hours`` of full-power slots."""
    return max(0.0, float(hours)) * max(0.0, float(max_kw))


def runtime_hours(intervals, start, end) -> float:
    """Total hours of ``[(on_from, on_to), ...]`` intervals clipped to [start, end).
    Datetimes or plain numbers (seconds), as long as they're consistent."""
    total = 0.0
    for a, b in intervals or []:
        lo = max(a, start)
        hi = min(b, end)
        if hi > lo:
            d = hi - lo
            total += d.total_seconds() if hasattr(d, "total_seconds") else float(d)
    return total / 3600.0


def on_intervals(states, end, is_on):
    """Fold a chronological ``[(timestamp, state_str), ...]`` list into on-intervals,
    the last one closed at ``end``. ``is_on(state_str) -> bool``."""
    out = []
    on_since = None
    for ts, state in states or []:
        if is_on(state):
            if on_since is None:
                on_since = ts
        elif on_since is not None:
            out.append((on_since, ts))
            on_since = None
    if on_since is not None:
        out.append((on_since, end))
    return out
