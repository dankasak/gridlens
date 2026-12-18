#!/usr/bin/env python3
"""Tests for the long-term minimum SOC mode (``soc_min_percent`` on an SOC-tracked
deferrable device — "try to stay above 50%", soc_min.py / FEATURES.md §9e).

Needs a REAL scipy solve, which the Claude add-on container can't install; run on the
LXC (same recipe as tests/test_lp_bonus.py):

    docker run --rm -v "$PWD":/w -w /tmp python:3.12-slim sh -c \
        "pip -q install numpy scipy && python3 -c 'import scipy.optimize, scipy.sparse, runpy; \
         runpy.run_path(\"/w/tests/test_soc_min.py\", run_name=\"__main__\")'"

    (-w /tmp and the scipy pre-import are both needed: this package's own datetime.py
    shadows the stdlib one once the component dir is on sys.path, and numpy's C
    extension then fails to import — "PyCapsule_Import could not import module
    datetime", which the SKIP guard below reports as scipy missing.)

Covered:
  1. Above the minimum: no required energy, even with a big daily_kwh.
  2. Below the minimum: exactly the gap (plug-side) is charged, in the cheap slots.
  3. Capped value: import dearer than soc_min_value -> shortfall instead of buying;
     cheaper -> buys.
  4. Below the minimum: recovered by the end of the 24 h grace, cheap slots after are free.
  5. An active ad-hoc charge target wins over the minimum.
  6. Above the minimum, spill is still soaked up as bonus.
  7. A minimum above the ceiling is clamped to the ceiling.
  8. Status carries min_percent / min_shortfall_kwh.
  9. Forecast driving draw: charges ahead of the dip, in the cheap window.
 10. Waits for tomorrow's sun when the projected SOC stays above the minimum till then.
 11. Slot 0's draw counts (live control only acts on slot 0).
 12. _soc_min_drain: away-slot placement, full day sums to the average, no double count.
 13. An impossible drain is a priced shortfall, never an infeasible solve.
 14. A learned per-slot drain (SOC history) is used in preference, and reported.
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


def check(name: str, condition: bool, detail: str = "") -> None:
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not condition else ""))
    if not condition:
        _FAILURES.append(name)


def _optimizer():
    return BatteryOptimizer(
        capacity_kwh=10.0, max_charge_rate_kw=5.0, max_discharge_rate_kw=5.0,
        efficiency_percent=95.0, min_soc_percent=10.0, max_soc_percent=100.0,
    )


def _solve(solar, load, imp, exp, devs, **kw):
    kw.setdefault("slot_day_index", [0] * len(solar))
    kw.setdefault("soc_reward", 0.0003)
    kw.setdefault("terminal_soc_value", sum(exp) / len(exp))
    return _optimizer().optimize_hourly_schedule(
        solar, load, imp, exp, initial_soc_percent=50.0, deferrable_loads=devs,
        timestep_hours=1.0, **kw,
    )


def _ev(soc=40.0, minimum=50.0, daily=10.0, **extra):
    d = {
        "daily_kwh": daily, "max_kw": 7.0, "hour_mask": None, "name": "ev",
        "soc_capacity_kwh": 60.0, "soc_initial_percent": soc, "soc_max_percent": 90.0,
        "soc_charge_efficiency_percent": 90.0, "soc_min_percent": minimum,
        "soc_min_value": 0.50, "soc_min_slot": 24,
    }
    d.update(extra)
    return d


def _draw(res, i=0):
    return [r["deferrable_per_device"][i] for r in res["schedule"]]


def _bonus(res, i=0):
    return [r.get("bonus_per_device", [0.0] * (i + 1))[i] for r in res["schedule"]]


ZERO = [0.0] * 24
LOAD = [0.5] * 24
# 30c most of the day, a 10c overnight window at slots 2-5, a 45c evening peak.
IMP = [0.30, 0.30, 0.10, 0.10, 0.10, 0.10] + [0.30] * 11 + [0.45] * 4 + [0.30] * 3


def test_above_min_no_requirement():
    res = _solve(ZERO, LOAD, IMP, ZERO, [_ev(soc=70.0)])
    check("1. above min -> no draw", sum(_draw(res)) < 1e-3, f"draw={sum(_draw(res)):.3f}")
    check("1. solver is lp", str(res["solver"]).startswith("lp/"), res["solver"])


def test_below_min_charges_gap_cheaply():
    res = _solve(ZERO, LOAD, IMP, ZERO, [_ev(soc=40.0)])
    gap = (50.0 - 40.0) / 100.0 * 60.0 / 0.9
    d = _draw(res)
    check("2. below min -> charges the gap", abs(sum(d) - gap) < 1e-2,
          f"draw={sum(d):.3f} gap={gap:.3f}")
    cheap = sum(d[2:6])
    check("2. gap charged in the 10c window", cheap > gap - 1e-2,
          f"cheap={cheap:.3f} draw={[round(x, 2) for x in d]}")


def test_capped_value():
    dear = [1.00] * 24
    res = _solve(ZERO, LOAD, dear, ZERO, [_ev(soc=40.0, soc_min_value=0.50)])
    st = res["ev_soc_status"][0]
    check("3. import dearer than value -> shortfall", sum(_draw(res)) < 1e-3,
          f"draw={sum(_draw(res)):.3f}")
    check("3. shortfall reported", st["min_shortfall_kwh"] > 6.0, str(st))
    res2 = _solve(ZERO, LOAD, dear, ZERO, [_ev(soc=40.0, soc_min_value=2.00)])
    check("3. import cheaper than value -> buys", sum(_draw(res2)) > 6.0,
          f"draw={sum(_draw(res2)):.3f}")


def test_recovered_by_grace_then_free():
    """Below the minimum: recovered by the end of the 24 h grace — and the 1c day
    straight after it is fair game (the old 24 h-window version pinned it to 0)."""
    imp = IMP[:12] + [0.30] * 12 + [0.01] * 24
    sdi = [0] * 12 + [1] * 24 + [2] * 12
    res = _solve([0.0] * 48, [0.5] * 48, imp, [0.0] * 48, [_ev(soc=40.0)],
                 slot_day_index=sdi)
    d = _draw(res)
    gap = (50.0 - 40.0) / 100.0 * 60.0 / 0.9
    check("4. gap met by the end of the grace", sum(d[:25]) > gap - 1e-2,
          f"by_grace={sum(d[:25]):.3f} gap={gap:.3f}")
    check("4. no mandatory charge beyond the gap", sum(d) < gap + 1e-2, f"total={sum(d):.3f}")


def test_charge_target_wins():
    ev = _ev(soc=70.0, charge_target_percent=80.0, charge_target_slot=10)
    res = _solve(ZERO, LOAD, IMP, ZERO, [ev])
    want = (80.0 - 70.0) / 100.0 * 60.0 / 0.9
    got = sum(_draw(res)[:10])
    check("5. charge target overrides min", got > want - 1e-2, f"got={got:.3f} want={want:.3f}")
    check("5. status not in min mode", res["ev_soc_status"][0]["min_percent"] == 0.0)


def test_spill_bonus_above_min():
    solar = [0.0] * 7 + [8.0] * 10 + [0.0] * 7
    res = _solve(solar, LOAD, IMP, ZERO, [_ev(soc=70.0, bonus_value=0.01)])
    check("6. spill soaked up as bonus above min", sum(_bonus(res)) > 5.0,
          f"bonus={sum(_bonus(res)):.2f}")


def test_min_clamped_to_ceiling():
    res = _solve(ZERO, LOAD, IMP, ZERO, [_ev(soc=85.0, minimum=95.0)])
    st = res["ev_soc_status"][0]
    check("7. min clamped to ceiling", st["min_percent"] == 90.0, str(st["min_percent"]))
    want = (90.0 - 85.0) / 100.0 * 60.0 / 0.9
    check("7. charges only up to the ceiling", abs(sum(_draw(res)) - want) < 1e-2,
          f"draw={sum(_draw(res)):.3f} want={want:.3f}")


def test_status_fields():
    res = _solve(ZERO, LOAD, IMP, ZERO, [_ev(soc=40.0)])
    st = res["ev_soc_status"][0]
    check("8. status min_percent", st["min_percent"] == 50.0, str(st))
    check("8. no shortfall when cheap", st["min_shortfall_kwh"] < 1e-3, str(st))


def test_drain_precharges():
    """At 55% with a 50% minimum and a 15%/day forecast drive, it charges ahead of the
    dip — in the cheap overnight window — rather than waiting to fall below."""
    ev = _ev(soc=55.0, soc_min_drain_kwh=10.0)   # 10 kWh plug-side = 9 kWh = 15%
    res = _solve(ZERO, LOAD, IMP, ZERO, [ev])
    d = _draw(res)
    need = (50.0 - (55.0 - 15.0)) / 100.0 * 60.0 / 0.9
    check("9. pre-charges for the forecast drive", abs(sum(d) - need) < 0.05,
          f"draw={sum(d):.3f} need={need:.3f}")
    check("9. in the 10c window", sum(d[2:6]) > need - 0.05, f"draw={[round(x, 2) for x in d]}")
    check("9. no shortfall", res["ev_soc_status"][0]["min_shortfall_kwh"] < 1e-3)


def test_waits_for_sun():
    """70% with a 10%/day drive crosses 50% only at the end of day 2: grid charging on
    day 1 is pointless when day 2's spill can cover it."""
    solar = [0.0] * 30 + [9.0] * 8 + [0.0] * 10
    imp = [0.30] * 48
    # 6 kWh battery-side = 10%/day; a 52% minimum is only threatened near the horizon end.
    ev = _ev(soc=70.0, minimum=52.0, soc_min_drain_kwh=6.0 / 0.9)
    sdi = [0] * 24 + [1] * 24
    res = _solve(solar, [0.5] * 48, imp, [0.0] * 48, [ev], slot_day_index=sdi)
    d = _draw(res)
    check("10. nothing bought on day 1", sum(d[:24]) < 1e-3, f"day1={sum(d[:24]):.3f}")
    check("10. charged from day-2 sun", sum(d[30:38]) > 0.5, f"sun={sum(d[30:38]):.3f}")


def test_slot0_counts():
    """The cheapest slot is slot 0 — the only one live control acts on. It must be usable,
    or each replan would push the charge one slot later forever."""
    imp = [0.05] + [0.30] * 23
    res = _solve(ZERO, LOAD, imp, ZERO, [_ev(soc=40.0)])
    check("11. slot 0 used for the floor", _draw(res)[0] > 1.0, f"slot0={_draw(res)[0]:.3f}")


def test_drain_profile():
    from battery_optimizer import _soc_min_drain
    mask = [1] * 8 + [0] * 10 + [1] * 6
    day_groups = [(0, list(range(24))), (1, list(range(24, 48)))]
    dr = _soc_min_drain(9.0, mask * 2, 48, 24, day_groups)
    check("12. a full day sums to the daily draw", abs(sum(dr[:24]) - 9.0) < 1e-9, str(sum(dr[:24])))
    check("12. no draw while plugged in", sum(dr[0:8]) == 0 and sum(dr[18:24]) == 0)
    part = _soc_min_drain(9.0, (mask * 2)[12:], 36, 24, [(0, list(range(12))), (1, list(range(12, 36)))])
    check("12. partial today only gets its remaining away slots", abs(sum(part[:12]) - 9.0 * 6 / 10) < 1e-9,
          str(sum(part[:12])))
    flat = _soc_min_drain(9.0, None, 24, 24, [(0, list(range(24)))])
    check("12. no schedule -> even spread", abs(flat[0] - 9.0 / 24) < 1e-12)


def test_impossible_drain_is_shortfall_not_infeasible():
    ev = _ev(soc=55.0, soc_min_drain_kwh=200.0, max_kw=1.0, soc_min_value=5.0)
    res = _solve(ZERO, LOAD, IMP, ZERO, [ev])
    check("13. still an LP solve", str(res["solver"]).startswith("lp/"), res["solver"])
    check("13. shortfall reported", res["ev_soc_status"][0]["min_shortfall_kwh"] > 10.0,
          str(res["ev_soc_status"][0]["min_shortfall_kwh"]))


def test_learned_drain_slots_used():
    """A learned per-slot profile (from the car's SOC history) replaces the charge-energy
    spread: a 6 kWh drive at slots 13-15 with the car at 52% must be pre-charged before
    13:00, and the status names the source."""
    drain = [0.0] * 24
    for t in (13, 14, 15):
        drain[t] = 2.0
    ev = _ev(soc=52.0, soc_min_drain_kwh=50.0, soc_min_drain_slots=drain)
    res = _solve(ZERO, LOAD, IMP, ZERO, [ev])
    d = _draw(res)
    st = res["ev_soc_status"][0]
    need = (6.0 - 0.02 * 60.0) / 0.9
    check("14. learned profile wins over charge energy", st["drain_source"] == "soc_history", str(st))
    check("14. horizon draw is the learned 6 kWh", abs(st["drain_kwh_horizon"] - 6.0) < 1e-6)
    check("14. pre-charged before the drive", abs(sum(d[:13]) - need) < 0.05,
          f"before={sum(d[:13]):.3f} need={need:.3f}")
    check("14. no shortfall", st["min_shortfall_kwh"] < 1e-3)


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
