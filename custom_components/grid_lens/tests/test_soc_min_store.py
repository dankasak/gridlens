#!/usr/bin/env python3
"""Pure tests for soc_min.py (storage shape of the long-term minimum SOC). No HA, no
pytest — run: python3 tests/test_soc_min_store.py"""
from __future__ import annotations

import importlib.util
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("soc_min", os.path.join(os.path.dirname(_HERE), "soc_min.py"))
sm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sm)

_FAILURES: list[str] = []


def check(name, cond, detail=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        _FAILURES.append(name)


def raises(fn):
    try:
        fn()
    except ValueError:
        return True
    return False


check("unset -> off", sm.read_percent({}, "s") == 0.0)
check("unset value -> default", sm.read_value({}, "s") == sm.DEFAULT_VALUE)
d = sm.write({}, "s", percent=50)
check("write percent", sm.read_percent(d, "s") == 50.0)
check("value untouched by percent write", sm.read_value(d, "s") == sm.DEFAULT_VALUE)
d2 = sm.write(d, "s", value=0.3)
check("write value keeps percent", sm.read_percent(d2, "s") == 50.0 and sm.read_value(d2, "s") == 0.3)
check("write is non-mutating", sm.read_value(d, "s") == sm.DEFAULT_VALUE)
check("other device untouched", sm.read_percent(sm.write(d2, "t", percent=20), "s") == 50.0)
check("percent > 100 rejected", raises(lambda: sm.write({}, "s", percent=101)))
check("negative value rejected", raises(lambda: sm.write({}, "s", value=-0.1)))
check("empty sensor rejected", raises(lambda: sm.write({}, "", percent=10)))
check("garbage stored -> safe", sm.read_percent({"s": {"percent": "x"}}, "s") == 0.0
      and sm.read_value({"s": "junk"}, "s") == sm.DEFAULT_VALUE)
check("window 30-min slots", sm.window_slots(30, 96) == 48)
check("window hourly", sm.window_slots(60, 48) == 24)
check("window capped at horizon", sm.window_slots(30, 20) == 20)

# --- learned driving profile
from datetime import datetime, timedelta
t0 = datetime(2026, 12, 1, 0, 0)
r = [(t0, 80.0)]                         # HA history includes the state at window start
for d in range(7):                       # 7 days: 10% drop 14:00-15:00, charge overnight
    base = t0 + timedelta(days=d)
    r += [(base + timedelta(hours=2), 80.0), (base + timedelta(hours=14, minutes=10), 75.0),
          (base + timedelta(hours=14, minutes=50), 70.0)]
prof = sm.drain_profile_from_history(r, now_local=t0 + timedelta(days=7))
check("profile learned", prof is not None)
hod, days = prof
check("drop credited to the hour observed", abs(hod[14] - 10.0) < 1e-9, str(hod[14]))
check("no drop elsewhere", sum(hod) - hod[14] < 1e-9)
check("days covered", abs(days - 7.0) < 1e-9)
glitch = [(t0, 80.0), (t0 + timedelta(hours=1), 0.0), (t0 + timedelta(hours=2), 79.0),
          (t0 + timedelta(days=4), 70.0)]
g = sm.drain_profile_from_history(glitch)
check("0% glitch ignored", g is not None and g[0][1] == 0.0 and abs(sum(g[0]) - 9.0 / 4) < 1e-9, str(g))
gap = [(t0, 80.0), (t0 + timedelta(hours=1), None), (t0 + timedelta(hours=5), 60.0),
       (t0 + timedelta(days=4), 60.0)]
check("no drop across an unknown gap", sum(sm.drain_profile_from_history(gap)[0]) == 0.0)
check("too little history -> None",
      sm.drain_profile_from_history([(t0, 80.0), (t0 + timedelta(days=1), 70.0)]) is None)
slots = sm.drain_slots(hod, 60.0, [t0 + timedelta(hours=14), t0 + timedelta(hours=14, minutes=30),
                                   t0 + timedelta(hours=15)], 30)
check("slots: 10%/h of 60 kWh in 30-min slots", abs(slots[0] - 3.0) < 1e-9 and abs(slots[1] - 3.0) < 1e-9
      and slots[2] == 0.0, str(slots))

print(f"\n{len(_FAILURES)} failure(s)" if _FAILURES else "\nall passed")
sys.exit(1 if _FAILURES else 0)
