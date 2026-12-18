#!/usr/bin/env python3
"""Tests for run mode ("Always run in schedule") and daily run-hours targets
(run_mode.py, battery_optimizer's 'fixed' device key).

Pure-helper tests run anywhere. The LP tests need a REAL scipy solve — scipy isn't
installable in the Claude add-on container, so they skip there; run on the LXC:

    docker run --rm -v "$PWD":/w -w /w python:3.12-slim \\
        sh -c "pip -q install numpy scipy && python3 tests/test_run_mode.py"

What's covered:
  1. Store read/write: defaults, validation, tidy-on-default.
  2. Runtime folding: on-intervals from state history, clipped to today.
  3. hours target -> kWh.
  4. LP: a fixed device draws exactly max_kw in every painted slot and 0 elsewhere,
     even when the painted slots are the most expensive of the day.
  5. LP: a fixed device ignores daily_kwh (no daily-total row).
  6. LP: a fixed device gets no bonus even with bonus_value set.
  7. LP: an hours target (daily_kwh = hours x max_kw) plans exactly that many
     full-power hours, in the cheapest allowed slots.
  8. LP: a fixed device alongside an ordinary one — the ordinary one still meets its
     daily target.

Run:  python3 tests/test_run_mode.py
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta

# Import scipy/numpy BEFORE the component dir goes on sys.path: its datetime.py shadows
# the stdlib module numpy's C extension imports, which reads as "scipy not available".
try:
    import numpy  # noqa: F401
    import scipy.optimize  # noqa: F401
    import scipy.sparse  # noqa: F401
except ImportError:
    pass

_HERE = os.path.dirname(os.path.abspath(__file__))
_COMPONENT = os.path.dirname(_HERE)
sys.path.insert(0, _COMPONENT)

import run_mode as rm  # noqa: E402

_FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    print(f"[{'PASS' if condition else 'FAIL'}] {name}" + (f" — {detail}" if detail and not condition else ""))
    if not condition:
        _FAILURES.append(name)


# ------------------------------------------------------------------ pure helpers
def test_store_shape():
    check("default mode", rm.read_mode({}, "s") == rm.MODE_OPTIMISE)
    check("default hours", rm.read_hours({}, "s") == 0.0)
    d = rm.write({}, "s", mode="always")
    check("write mode", rm.read_mode(d, "s") == "always")
    d = rm.write(d, "s", hours=4.5)
    check("write hours keeps mode", rm.read_mode(d, "s") == "always" and rm.read_hours(d, "s") == 4.5)
    d = rm.write(d, "s", mode="optimise", hours=0)
    check("back to defaults drops the entry", "s" not in d)
    for bad in ({"mode": "sometimes"}, {"hours": 25}, {"hours": -1}):
        try:
            rm.write({}, "s", **bad)
            check(f"rejects {bad}", False)
        except ValueError:
            check(f"rejects {bad}", True)
    check("malformed entry reads as default",
          rm.read_mode({"s": "junk"}, "s") == "optimise" and rm.read_hours({"s": {"hours": "x"}}, "s") == 0.0)


def test_runtime_folding():
    t0 = datetime(2026, 12, 18, 0, 0)
    states = [
        (t0, "off"),
        (t0 + timedelta(hours=2), "on"),
        (t0 + timedelta(hours=3, minutes=30), "off"),
        (t0 + timedelta(hours=5), "unavailable"),
        (t0 + timedelta(hours=9), "on"),
    ]
    end = t0 + timedelta(hours=10)
    iv = rm.on_intervals(states, end, lambda s: s == "on")
    check("two on-intervals, the open one closed at end", len(iv) == 2 and iv[-1][1] == end)
    check("runtime sums both", abs(rm.runtime_hours(iv, t0, end) - 2.5) < 1e-9,
          str(rm.runtime_hours(iv, t0, end)))
    check("clipped to window start",
          abs(rm.runtime_hours(iv, t0 + timedelta(hours=3), end) - 1.5) < 1e-9)
    check("hours -> kWh", rm.hours_target_kwh(4, 1.2) == 4.8 and rm.hours_target_kwh(-1, 2) == 0.0)


# ------------------------------------------------------------------ LP
def _optimizer():
    from battery_optimizer import BatteryOptimizer
    return BatteryOptimizer(
        capacity_kwh=10.0, max_charge_rate_kw=5.0, max_discharge_rate_kw=5.0,
        efficiency_percent=95.0, min_soc_percent=10.0, max_soc_percent=100.0,
    )


# Expensive evening peak 16-21, cheap overnight, modest solar midday.
IMP = [0.15] * 7 + [0.25] * 9 + [0.55] * 5 + [0.25] * 3
EXP = [0.03] * 24
SOLAR = [0.0] * 8 + [2.0, 3.0, 4.0, 4.0, 4.0, 3.0, 2.0] + [0.0] * 9
LOAD = [0.5] * 24


def _solve(devs, soc=10.0, **kw):
    kw.setdefault("slot_day_index", [0] * 24)
    return _optimizer().optimize_hourly_schedule(
        SOLAR, LOAD, IMP, EXP, initial_soc_percent=soc, deferrable_loads=devs,
        timestep_hours=1.0, **kw,
    )


def _per_device(result, i):
    return [row['deferrable_per_device'][i] for row in result['schedule']]


def test_lp_fixed_pins_painted_slots():
    # Painted 17:00-20:00 — the most expensive hours of the day.
    mask = [1 if 17 <= h < 20 else 0 for h in range(24)]
    r = _solve([{"daily_kwh": 0.0, "max_kw": 1.5, "hour_mask": mask, "fixed": True}])
    d = _per_device(r, 0)
    check("LP solved (not greedy fallback)", r.get('solver') not in ('greedy', 'none'),
          str(r.get('solver')))
    check("fixed: full power in every painted slot",
          all(abs(d[h] - 1.5) < 1e-6 for h in range(17, 20)), str(d))
    check("fixed: zero outside painted slots",
          all(abs(d[h]) < 1e-6 for h in range(24) if not 17 <= h < 20), str(d))


def test_lp_fixed_ignores_daily_kwh():
    mask = [1 if 10 <= h < 12 else 0 for h in range(24)]
    r = _solve([{"daily_kwh": 9.0, "max_kw": 1.0, "hour_mask": mask, "fixed": True}])
    check("fixed: daily_kwh ignored (2 painted h x 1 kW = 2 kWh)",
          abs(sum(_per_device(r, 0)) - 2.0) < 1e-6, str(sum(_per_device(r, 0))))


def test_lp_fixed_no_bonus():
    mask = [1 if 10 <= h < 12 else 0 for h in range(24)]
    r = _solve([{"daily_kwh": 0.0, "max_kw": 1.0, "hour_mask": mask, "fixed": True,
                 "bonus_value": 0.5}])
    bonus = sum(sum(row.get('bonus_per_device', [0.0]) or [0.0]) for row in r['schedule'])
    check("fixed: no bonus energy", bonus < 1e-6, str(bonus))


def test_lp_hours_target_plans_exact_hours():
    # 3 h/day at 1.2 kW, allowed any time -> 3.6 kWh in full-power hours, cheap ones.
    hours, max_kw = 3.0, 1.2
    r = _solve([{"daily_kwh": rm.hours_target_kwh(hours, max_kw), "max_kw": max_kw}])
    d = _per_device(r, 0)
    check("hours target: total = hours x max_kw", abs(sum(d) - hours * max_kw) < 1e-6, str(sum(d)))
    check("hours target: avoids the 16-21 peak", all(d[h] < 1e-6 for h in range(16, 21)), str(d))


def test_lp_fixed_alongside_ordinary():
    mask = [1 if 18 <= h < 20 else 0 for h in range(24)]
    r = _solve([
        {"daily_kwh": 0.0, "max_kw": 2.0, "hour_mask": mask, "fixed": True},
        {"daily_kwh": 5.0, "max_kw": 2.5},
    ])
    check("ordinary device still meets its target",
          abs(sum(_per_device(r, 1)) - 5.0) < 1e-6, str(sum(_per_device(r, 1))))
    check("fixed device still pinned", abs(sum(_per_device(r, 0)) - 4.0) < 1e-6)


if __name__ == "__main__":
    test_store_shape()
    test_runtime_folding()
    try:
        import scipy  # noqa: F401
        have_scipy = True
    except ImportError:
        have_scipy = False
        print("SKIP LP tests: scipy not available (run on the LXC — see module docstring)")
    if have_scipy:
        test_lp_fixed_pins_painted_slots()
        test_lp_fixed_ignores_daily_kwh()
        test_lp_fixed_no_bonus()
        test_lp_hours_target_plans_exact_hours()
        test_lp_fixed_alongside_ordinary()
    if _FAILURES:
        print(f"\n{len(_FAILURES)} FAILED: {', '.join(_FAILURES)}")
        sys.exit(1)
    print("\nOK — run mode behaves.")
