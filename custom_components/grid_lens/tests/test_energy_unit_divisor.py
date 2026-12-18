#!/usr/bin/env python3
"""plan_calculator.energy_unit_divisor — the energy twin of power_unit_divisor. Just
after a restart a slow integration's meter has no state; the deferrable-history read
then took Wh for kWh (Wattpilot, 2026-12-18: 10,074 kWh/day). The registry knows the unit.

plan_calculator imports Home Assistant, so the function is pulled out with ast and run
against stubs. Run: python3 tests/test_energy_unit_divisor.py"""
from __future__ import annotations

import ast
import logging
import os
import sys
import textwrap
import types

_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "plan_calculator.py")
src = open(_SRC).read()
tree = ast.parse(src)
ns = {"_LOGGER": logging.getLogger("t")}
for node in tree.body:
    if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "_ENERGY_DIVISORS" for t in node.targets):
        exec(ast.get_source_segment(src, node), ns)
    if isinstance(node, ast.FunctionDef) and node.name == "energy_unit_divisor":
        exec("from __future__ import annotations\n" + textwrap.dedent(ast.get_source_segment(src, node)), ns)
fn = ns["energy_unit_divisor"]

_REG: dict = {}
er = types.ModuleType("homeassistant.helpers.entity_registry")
er.async_get = lambda hass: types.SimpleNamespace(async_get=lambda eid: _REG.get(eid))
helpers = types.ModuleType("homeassistant.helpers")
helpers.entity_registry = er
sys.modules.update({"homeassistant": types.ModuleType("homeassistant"),
                    "homeassistant.helpers": helpers,
                    "homeassistant.helpers.entity_registry": er})

_FAILURES: list[str] = []


def check(name, cond, detail=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        _FAILURES.append(name)


def hass(states):
    return types.SimpleNamespace(states=types.SimpleNamespace(get=lambda eid: states.get(eid)))


def st(unit):
    return types.SimpleNamespace(attributes={"unit_of_measurement": unit})


check("state Wh", fn(hass({"s": st("Wh")}), "s") == 1000.0)
check("state kWh", fn(hass({"s": st("kWh")}), "s") == 1.0)
check("state MWh", fn(hass({"s": st("MWh")}), "s") == 0.001)
_REG["s"] = types.SimpleNamespace(unit_of_measurement="Wh")
check("no state -> registry Wh (the restart race)", fn(hass({}), "s") == 1000.0)
check("state wins over registry", fn(hass({"s": st("kWh")}), "s") == 1.0)
_REG.clear()
check("unknown -> None, never a guess", fn(hass({}), "s") is None)
check("state without unit -> registry", (_REG.update(s=types.SimpleNamespace(unit_of_measurement="Wh"))
                                         or fn(hass({"s": st("")}), "s")) == 1000.0)

print(f"\n{len(_FAILURES)} failure(s)" if _FAILURES else "\nall passed")
sys.exit(1 if _FAILURES else 0)
