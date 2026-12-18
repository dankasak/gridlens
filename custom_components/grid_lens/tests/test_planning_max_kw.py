#!/usr/bin/env python3
"""AdvisoryCoordinator._planning_max_kw — the plan's per-device rate is the configured
max_kw tightened by a modulating controller's live ceiling (user Max Current, e.g. the
Power Flow EV popup's charge-rate slider). Owner report 2026-12-18.

The coordinator imports Home Assistant, so this pulls just the method's source out with
ast and runs it against stubs. Run: python3 tests/test_planning_max_kw.py"""
from __future__ import annotations

import ast
import os
import sys
import textwrap

_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "advisory", "coordinator.py")
tree = ast.parse(open(_SRC).read())
fn = next(n for n in ast.walk(tree)
          if isinstance(n, ast.FunctionDef) and n.name == "_planning_max_kw")
ns = {"DOMAIN": "grid_lens"}
exec(textwrap.dedent(ast.get_source_segment(open(_SRC).read(), fn)), ns)
planning_max_kw = ns["_planning_max_kw"]

_FAILURES: list[str] = []


def check(name, cond, detail=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        _FAILURES.append(name)


class Modulating:
    def __init__(self, cap_w):
        self._cap = cap_w

    @property
    def cap_w(self):
        if isinstance(self._cap, Exception):
            raise self._cap
        return self._cap

    def set_current_cap_a(self, a):
        pass


class OnOff:
    cap_w = 1000.0  # would be wrong to apply: on/off devices have no runtime ceiling


class Fake:
    def __init__(self, controllers, sensors=("sensor.ev", "sensor.pool")):
        mgr = type("M", (), {"controllers": controllers})()
        self.hass = type("H", (), {"data": {"grid_lens": {"e1_load_control": mgr}}})()
        self.entry = type("E", (), {"entry_id": "e1"})()
        self._sensors = list(sensors)

    def _cfg(self, key, default=None):
        return self._sensors if key == "deferrable_load_sensors" else default


f = Fake({0: Modulating(3680.0), 1: OnOff()})
check("user cap below rating wins", abs(planning_max_kw(f, "sensor.ev", 7.68) - 3.68) < 1e-9)
check("cap above rating never raises it",
      planning_max_kw(Fake({0: Modulating(11000.0)}), "sensor.ev", 7.68) == 7.68)
check("on/off controller ignored", planning_max_kw(f, "sensor.pool", 1.5) == 1.5)
check("unconfigured max_kw stays 0", planning_max_kw(f, "sensor.ev", 0.0) == 0.0)
check("unknown sensor -> rating", planning_max_kw(f, "sensor.other", 7.68) == 7.68)
check("no controller yet -> rating", planning_max_kw(Fake({}), "sensor.ev", 7.68) == 7.68)
check("cap_w 0 (unknown) -> rating",
      planning_max_kw(Fake({0: Modulating(0.0)}), "sensor.ev", 7.68) == 7.68)
check("controller error -> rating",
      planning_max_kw(Fake({0: Modulating(RuntimeError("x"))}), "sensor.ev", 7.68) == 7.68)
nomgr = Fake({})
nomgr.hass.data = {"grid_lens": {}}
check("no load manager -> rating", planning_max_kw(nomgr, "sensor.ev", 7.68) == 7.68)

print(f"\n{len(_FAILURES)} failure(s)" if _FAILURES else "\nall passed")
sys.exit(1 if _FAILURES else 0)
