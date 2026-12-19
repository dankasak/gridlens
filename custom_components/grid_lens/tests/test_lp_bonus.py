#!/usr/bin/env python3
"""Tests for the LP's opportunistic "bonus" energy (battery_optimizer ``bonus_value``),
the LP-native mechanism that replaced Greedy Consumption's old forecast-surplus
condition (#3) on 2026-11-01 — see GRIDLENS_CHECKLIST.md. Live now: coordinator.py
sets ``bonus_value`` straight on the device dict it hands to the real solve
(``advisory/coordinator.py``'s ``_device_bonus_eligible`` gate), and planner.py folds
the result directly into ``DispatchInterval.deferrable_w`` — there is no separate
shadow solve any more. These tests call ``BatteryOptimizer.optimize_hourly_schedule``
directly, the same call the live solve makes, so they were never shadow-specific.

These need a REAL scipy solve. scipy isn't installable in the Claude add-on container,
so every solve test skips there; run on the LXC (GRIDLENS_CHECKLIST.md):

    docker run --rm -v "$PWD":/w -w /tmp python:3.12-slim sh -c \
        "pip -q install numpy scipy && python3 -c 'import scipy.optimize, scipy.sparse, runpy; \
         runpy.run_path(\"/w/tests/test_lp_bonus.py\", run_name=\"__main__\")'"

    (-w /tmp and the scipy pre-import are both needed: this package's own datetime.py
    shadows the stdlib one once the component dir is on sys.path, and numpy's C
    extension then fails to import — "PyCapsule_Import could not import module
    datetime", which the SKIP guard below reports as scipy missing.)

What's covered:
  1. No bonus_value -> no bonus anywhere, and the solve is unchanged.
  2. Spill priced at $0 is soaked up as bonus.
  3. Paid export (above the bonus value) is NOT diverted to bonus.
  4. Battery energy needed later for expensive import is NOT spent on bonus.
  5. Front-loading: when the device can't absorb the afternoon spill in the
     afternoon alone, the LP draws bonus earlier, refilling the battery from spill.
  6. An SOC-tracked device's bonus respects its SOC ceiling.
  7. def + bonus never exceeds the device's rating in a slot.
  8. Bonus is scoped to day 0 (no bonus on later calendar days).
  9. Minimum Export Price: below-floor export counts as spill.
 10. The bonus can land in SLOT 0 — the only slot live control would act on.
 11. The reported per-device SOC curve rises through bonus-only charge slots.
 12. A multi-day bonus window (min-SOC EV) takes today's free spill before tomorrow's.
 13. ...even when the device's window closes BEFORE today's spill starts (the live
     2026-12-20 shape): soc_reward alone used to push the whole block to tomorrow.
 14. ...but never by draining the house battery into the device before sunrise.
 15. Part-sun morning slots earn the full earlier-day credit: today's in-window sun
     goes to the device rather than being exported later while tomorrow takes the rest.
 16. At 30-min resolution (live), the house battery is drained into the device down to
     its floor by the time the window closes, when later $0 spill refills it.

Run:  python3 test_lp_bonus.py
"""
from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_COMPONENT = os.path.dirname(_HERE)
sys.path.insert(0, os.path.dirname(_COMPONENT))
sys.path.insert(0, _COMPONENT)

from battery_optimizer import BatteryOptimizer  # noqa: E402

_FAILURES: list[str] = []
BONUS = 0.01


def check(name: str, condition: bool, detail: str = "") -> None:
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not condition else ""))
    if not condition:
        _FAILURES.append(name)


def _optimizer(capacity=10.0, rate=5.0):
    return BatteryOptimizer(
        capacity_kwh=capacity, max_charge_rate_kw=rate, max_discharge_rate_kw=rate,
        efficiency_percent=95.0, min_soc_percent=10.0, max_soc_percent=100.0,
    )


# 24 hourly slots, all calendar day 0 unless a test says otherwise.
def _solar(peak, start=7, end=18):
    out = []
    for h in range(24):
        if start <= h < end:
            mid = (start + end - 1) / 2
            out.append(max(0.0, peak * (1 - abs(h - mid) / ((end - start) / 2))))
        else:
            out.append(0.0)
    return out


def _solve(opt, solar, load, imp, exp, devs, soc=50.0, **kw):
    kw.setdefault("slot_day_index", [0] * len(solar))
    kw.setdefault("soc_reward", 0.0003)
    kw.setdefault("terminal_soc_value", sum(exp) / len(exp))
    return opt.optimize_hourly_schedule(
        solar, load, imp, exp, initial_soc_percent=soc, deferrable_loads=devs,
        timestep_hours=1.0, **kw,
    )


def _bonus(res, i=0):
    return [row.get("bonus_per_device", [0.0] * (i + 1))[i] for row in res["schedule"]]


def _dev(bonus=True, max_kw=2.0, daily=2.0, **extra):
    d = {"daily_kwh": daily, "max_kw": max_kw, "hour_mask": None, "name": "dev"}
    if bonus:
        d["bonus_value"] = BONUS
    d.update(extra)
    return d


LOAD = [0.5] * 24
IMP = [0.30] * 7 + [0.20] * 10 + [0.45] * 4 + [0.30] * 3


def test_no_bonus_is_unchanged():
    opt = _optimizer()
    solar = _solar(8.0)
    base = _solve(opt, solar, LOAD, IMP, [0.0] * 24, [_dev(bonus=False)])
    check("1. no bonus_value -> zero bonus", sum(_bonus(base)) < 1e-6)
    check("1. solver is lp", str(base["solver"]).startswith("lp/"), base["solver"])


def test_spill_soaked_up():
    opt = _optimizer()
    res = _solve(opt, _solar(8.0), LOAD, IMP, [0.0] * 24, [_dev()])
    base = _solve(opt, _solar(8.0), LOAD, IMP, [0.0] * 24, [_dev(bonus=False)])
    b = sum(_bonus(res))
    check("2. $0 spill -> bonus taken", b > 5.0, f"bonus={b:.2f}")
    # Bonus may also use battery energy the horizon-end valuation prices at $0 here
    # (mean export rate = 0), but must never be funded by paid import.
    check("2. bonus never adds paid import",
          res["total_import_kwh"] <= base["total_import_kwh"] + 1e-3,
          f"import {base['total_import_kwh']:.2f} -> {res['total_import_kwh']:.2f}")


def test_paid_export_kept():
    opt = _optimizer()
    res = _solve(opt, _solar(8.0), LOAD, IMP, [0.08] * 24, [_dev()])
    b = sum(_bonus(res))
    check("3. 8c export -> no bonus", b < 1e-3, f"bonus={b:.3f}")


def test_battery_not_drained_for_bonus_when_needed_later():
    opt = _optimizer(capacity=20.0)
    # Modest solar the battery can absorb entirely, and a house load big enough that
    # every stored kWh displaces 30-45c import later — none of it is spare.
    res = _solve(opt, _solar(3.0), [1.5] * 24, IMP, [0.0] * 24, [_dev()], soc=20.0)
    b = sum(_bonus(res))
    check("4. no spill, costly evening -> no bonus", b < 0.05, f"bonus={b:.3f}")


def test_front_loading():
    opt = _optimizer(capacity=10.0, rate=5.0)
    # Morning sun the battery could take, then a large afternoon spill.
    solar = [0.0] * 7 + [1.5, 2.0, 2.5, 3.0] + [8.0] * 5 + [2.0, 1.0] + [0.0] * 6
    dev = _dev(max_kw=1.0, daily=0.0)
    res = _solve(opt, solar, LOAD, IMP, [0.0] * 24, [dev], soc=40.0)
    b = _bonus(res)
    morning = sum(b[7:11])
    total = sum(b)
    check("5. bonus also drawn before the spill (front-load)", morning > 1.0,
          f"morning={morning:.2f} per-slot={[round(x, 2) for x in b]}")
    check("5. total bonus exceeds what the spill hours alone allow (7 h x 1 kW)",
          total > 7.0 + 1e-3, f"total={total:.2f}")


def test_soc_ceiling_caps_bonus():
    opt = _optimizer()
    dev = _dev(max_kw=7.0, daily=0.0, soc_capacity_kwh=10.0, soc_initial_percent=70.0,
               soc_max_percent=80.0, soc_charge_efficiency_percent=90.0)
    res = _solve(opt, _solar(10.0), LOAD, IMP, [0.0] * 24, [dev])
    # def_i[0] is excluded: the pre-existing SOC model leaves slot 0's planned draw out
    # of the device's SOC (OPEN_ITEMS.md). The bonus, slot 0 included, must fit.
    total = sum(_bonus(res)) + sum(r["deferrable_per_device"][0] for r in res["schedule"][1:])
    headroom = (8.0 - 7.0) / 0.9
    check("6. SOC ceiling caps def + bonus", total <= headroom + 1e-3,
          f"total={total:.3f} headroom={headroom:.3f}")


def test_rating_shared():
    opt = _optimizer()
    dev = _dev(max_kw=2.0, daily=6.0)
    res = _solve(opt, _solar(10.0), LOAD, IMP, [0.0] * 24, [dev])
    worst = max(
        r["deferrable_per_device"][0] + r["bonus_per_device"][0] for r in res["schedule"]
    )
    check("7. def + bonus <= max_kw*dt", worst <= 2.0 + 1e-6, f"worst={worst:.3f}")


def test_bonus_day0_only():
    opt = _optimizer()
    solar = _solar(8.0) * 2
    imp = IMP * 2
    sdi = [0] * 12 + [1] * 24 + [2] * 12   # horizon starts at noon
    res = _solve(opt, solar, LOAD * 2, imp, [0.0] * 48, [_dev()], slot_day_index=sdi)
    b = _bonus(res)
    check("8. no bonus after day 0", sum(b[12:]) < 1e-6, f"later={sum(b[12:]):.3f}")


def test_min_export_price_floor():
    opt = _optimizer()
    exp = [0.03] * 24
    with_floor = _solve(opt, _solar(8.0), LOAD, IMP, exp, [_dev()], min_export_price=0.05)
    no_floor = _solve(opt, _solar(8.0), LOAD, IMP, exp, [_dev()])
    check("9. 3c export under a 5c floor -> bonus", sum(_bonus(with_floor)) > 5.0,
          f"bonus={sum(_bonus(with_floor)):.2f}")
    check("9. 3c export with no floor -> no bonus", sum(_bonus(no_floor)) < 1e-3,
          f"bonus={sum(_bonus(no_floor)):.3f}")


def test_bonus_can_land_in_slot_0():
    """The bonus must be allocatable to slot 0 — the only slot live control acts on.

    Why this is pinned: over shadow mode's first 26 h (2026-10-16/17) the published
    ``lp_bonus_w`` — slot 0's bonus — was 0 in 929 of 941 samples, while
    ``lp_bonus_kwh_ahead`` was non-zero in 524 of them. The solve kept saying "bonus
    later, none now". That is legitimate whenever the plan already fills slot 0 at the
    device's rating (test 7 covers the sharing), but it is also exactly the shape a
    rolling-horizon "always defer" bug makes: each replan pushes the bonus one slot out
    and it never executes. Known adjacent defect, still unfixed: ``ev_soc[0]`` is pinned
    to ``initial_kwh`` without slot 0's draw (OPEN_ITEMS). So assert the reachable case
    directly — spill in slot 0, with the daily target too small to claim the whole rating.
    """
    opt = _optimizer()
    solar = [12.0] + _solar(8.0)[1:]        # spilling right now, not just this afternoon
    res = _solve(opt, solar, LOAD, IMP, [0.0] * 24, [_dev(max_kw=2.0, daily=0.5)])
    b = _bonus(res)
    slot0 = res["schedule"][0]
    check("10. bonus can land in slot 0", b[0] > 1e-3,
          f"slot0_bonus={b[0]:.3f} total_bonus={sum(b):.2f}")
    check("10. slot 0 def + bonus <= max_kw",
          slot0["deferrable_per_device"][0] + b[0] <= 2.0 + 1e-6,
          f"def={slot0['deferrable_per_device'][0]:.3f} bonus={b[0]:.3f}")


def test_soc_curve_includes_bonus():
    """The card's dashed SOC line (deferrable_soc_percent) must climb through a
    bonus-only charge block. It integrated only def_i, so a morning of pure LP-bonus
    EV charging drew SOC sagging downward (2026-12-19, Xpeng)."""
    opt = _optimizer()
    dev = _dev(max_kw=7.0, daily=0.0, soc_capacity_kwh=60.0, soc_initial_percent=50.0,
               soc_max_percent=90.0, soc_charge_efficiency_percent=90.0)
    res = _solve(opt, _solar(10.0), LOAD, IMP, [0.0] * 24, [dev])
    sched = res["schedule"]
    b = _bonus(res)
    socs = [r.get("deferrable_soc_percent", {}).get(0) for r in sched]
    pairs = [(t, b[t]) for t in range(len(sched) - 1)
             if b[t] > 0.1 and socs[t] is not None and socs[t + 1] is not None]
    check("11. scenario has bonus charge with a tracked SOC", bool(pairs),
          f"bonus={sum(b):.2f}")
    bad = [(t, socs[t], socs[t + 1]) for t, _ in pairs if socs[t + 1] <= socs[t] + 1e-6]
    check("11. SOC curve rises through bonus slots", not bad, f"flat/falling at {bad[:3]}")


def test_bonus_prefers_today_over_tomorrow():
    """A min-SOC EV's bonus window spans the whole horizon. With identical $0 spill on
    both days and only one day's worth of headroom, today vs tomorrow is an exact tie
    the solver used to resolve arbitrarily — the Xpeng's Sunday block flipped to
    Monday between replans (2026-12-20). The bonus tie-break must pick today.
    Guard, not a reproduction: scipy happened to resolve this synthetic tie toward
    day 0 even before the tie-break existed (checked 2026-12-20, 7 variants) —
    vertex choice on an exact tie isn't controllable from a test."""
    opt = _optimizer(capacity=10.0, rate=5.0)
    solar = _solar(8.0) * 2
    dev = _dev(max_kw=7.0, daily=0.0, soc_capacity_kwh=60.0, soc_initial_percent=80.0,
               soc_max_percent=90.0, soc_charge_efficiency_percent=90.0,
               soc_min_percent=40.0, soc_min_value=0.5, soc_min_slot=24)
    res = _solve(opt, solar, LOAD * 2, IMP * 2, [0.0] * 48, [dev],
                 slot_day_index=[0] * 24 + [1] * 24)
    b = _bonus(res)
    day0, day1 = sum(b[:24]), sum(b[24:])
    headroom = 60.0 * 0.10 / 0.9
    check("12. bonus fills headroom", day0 + day1 > headroom - 0.05,
          f"day0={day0:.2f} day1={day1:.2f} headroom={headroom:.2f}")
    check("12. bonus taken today, not deferred to tomorrow", day1 < 0.05,
          f"day0={day0:.2f} day1={day1:.2f}")


def _closing_window_solve(close_hour):
    """Device allowed 00:00-close_hour today, 09:00-15:00 tomorrow; strong sun both days."""
    mask = ([1.0 if t < close_hour else 0.0 for t in range(24)]
            + [1.0 if 9 <= t < 15 else 0.0 for t in range(24)])
    dev = _dev(max_kw=7.0, daily=0.0, soc_capacity_kwh=60.0, soc_initial_percent=70.0,
               soc_max_percent=90.0, soc_charge_efficiency_percent=90.0,
               soc_min_percent=40.0, soc_min_value=0.5, soc_min_slot=24, hour_mask=mask)
    return _solve(_optimizer(capacity=10.0, rate=5.0), _solar(8.0) * 2, LOAD * 2, IMP * 2,
                  [0.0] * 48, [dev], slot_day_index=[0] * 24 + [1] * 24, soc=60.0)


def test_bonus_today_when_window_closes_before_spill():
    """Live 2026-12-20: Sunday window closed 11:30, spill from 12:00. Taking morning
    solar into the car delays the house battery's fill by a few slots, which soc_reward
    priced above the 0.0003 tie-break, so the plan deferred the block to Monday.
    _BONUS_LATER_DAY_PENALTY must win. Reproduces: the pre-penalty code gave
    day0=0.40 day1=12.93 here."""
    b = _bonus(_closing_window_solve(11))
    day0, day1 = sum(b[:24]), sum(b[24:])
    check("13. window closes before spill -> bonus still mostly today", day0 > day1,
          f"day0={day0:.2f} day1={day1:.2f}")


def test_bonus_no_predawn_battery_drain():
    """Window closing at 06:00 (dark): the only way to bonus today is discharging the
    house battery into the device before sunrise — the 2026-11-12 shape. Dark slots get
    no earlier-day credit, so it must wait for tomorrow's sun."""
    b = _bonus(_closing_window_solve(6))
    check("14. no pre-dawn bonus from the house battery", sum(b[:24]) < 0.05,
          f"day0={sum(b[:24]):.2f}")


def test_part_sun_morning_counts_as_today():
    """Live 2026-12-20 after cf571f2: a coverage-scaled day credit priced today's
    part-sun morning slots (surplus < the charger's rating) above tomorrow's full-sun
    slot, so the car took only 7 kWh today (one slot) and deferred 6.3 to tomorrow while
    today's morning sun was exported. Today-only, the same rig fits 10.9 kWh."""
    b = _bonus(_closing_window_solve(11))
    day0 = sum(b[:24])
    check("15. most of today's in-window sun goes to the device", day0 > 10.0,
          f"day0={day0:.2f} day1={sum(b[24:]):.2f}")


def test_battery_drained_to_floor_at_half_hour_resolution():
    """Live 2026-12-20, Xpeng home until 11:30, ~40 kWh of $0 spill from midday. Owner's
    spec: drain the house battery into the car, down to its floor, to the extent later
    spill refills it. soc_reward is per SLOT, so at 30-min resolution holding the
    battery lower costs twice what the hourly rig sees — the 0.2c/day ladder lost to it
    and the car started at 09:30 with the battery still at 34% when it left. Before:
    day0=11.8 kWh, battery 34% at 11:30. After: ~15 kWh, battery at its 20% floor."""
    def half(xs):
        return [x / 2 for x in xs for _ in (0, 1)]
    solar = half(_solar(9.0)) * 2
    imp = ([0.216] * 30 + [0.542] * 12 + [0.216] * 6) * 2
    exp = ([0.03] * 34 + [0.28] * 8 + [0.03] * 6) * 2
    mask = ([1.0 if t < 23 else 0.0 for t in range(48)]
            + [1.0 if 19 <= t < 30 else 0.0 for t in range(48)])
    dev = _dev(max_kw=7.68, daily=0.0, soc_capacity_kwh=87.5, soc_initial_percent=70.0,
               soc_max_percent=90.0, soc_charge_efficiency_percent=90.0, soc_min_percent=40.0,
               soc_min_value=0.5, soc_min_slot=48, hour_mask=mask)
    opt = BatteryOptimizer(capacity_kwh=22.7, max_charge_rate_kw=10.0, max_discharge_rate_kw=10.0,
                           efficiency_percent=95.0, min_soc_percent=20.0, max_soc_percent=100.0)
    res = opt.optimize_hourly_schedule(
        solar, [0.25] * 96, imp, exp, initial_soc_percent=39.0, deferrable_loads=[dev],
        timestep_hours=0.5, slot_day_index=[0] * 48 + [1] * 48,
        soc_reward=0.0003, terminal_soc_value=0.03, min_export_price=0.05,
    )
    b = _bonus(res)
    soc_at_close = res["schedule"][23]["soc_percent"]   # 11:30, window just closed
    check("16. car takes today's available energy", sum(b[:48]) > 14.5,
          f"day0={sum(b[:48]):.1f} day1={sum(b[48:]):.1f}")
    check("16. house battery at its floor when the car leaves", soc_at_close < 21.0,
          f"soc@11:30={soc_at_close:.1f}%")


if __name__ == "__main__":
    try:
        import scipy  # noqa: F401
    except ImportError:
        print("SKIP: scipy not available (run on the LXC — see module docstring)")
        sys.exit(0)
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print(f"\n{len(_FAILURES)} failure(s)" if _FAILURES else "\nall passed")
    sys.exit(1 if _FAILURES else 0)
