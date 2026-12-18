#!/usr/bin/env python3
"""Tests for the advisory base-load de-duplication (Defect 1, the phantom-demand bug).

The advisory feeds the whole-home consumption sensor as base load AND re-adds the EV +
Sigen smart-load as deferrable LP variables. Those devices are already metered inside the
whole-home sensor, so their energy is counted twice (~15 kWh/day of phantom demand →
phantom grid-charging). The fix subtracts each deferrable device's hour-of-day energy from
the base-load vector before it becomes the forecaster — mirroring the main engine's
plan_calculator._subtract_ev_from_load — so deferrable demand is represented exactly once.

These tests exercise the REAL AdvisoryCoordinator._subtract_deferrable_from_load logic.
Home Assistant / scipy are not importable here, so their modules (and the sibling advisory
modules coordinator.py imports) are stubbed and coordinator.py is loaded directly by path.

Run:  python3 test_advisory_load_dedup.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import types

_HERE = os.path.dirname(os.path.abspath(__file__))
_COMPONENT = os.path.dirname(_HERE)  # .../custom_components/grid_lens


def _mod(name: str) -> types.ModuleType:
    m = types.ModuleType(name)
    sys.modules[name] = m
    return m


def _install_stubs() -> None:
    """Minimal stand-ins so coordinator.py imports without HA / scipy / siblings."""
    ha = _mod("homeassistant")
    ce = _mod("homeassistant.config_entries")
    ce.ConfigEntry = type("ConfigEntry", (), {})
    core = _mod("homeassistant.core")
    core.HomeAssistant = type("HomeAssistant", (), {})
    ha.config_entries = ce
    ha.core = core

    helpers = _mod("homeassistant.helpers")
    event = _mod("homeassistant.helpers.event")
    event.async_call_later = lambda *a, **k: (lambda: None)
    uc = _mod("homeassistant.helpers.update_coordinator")
    uc.DataUpdateCoordinator = type("DataUpdateCoordinator", (), {})
    storage = _mod("homeassistant.helpers.storage")
    storage.Store = type("Store", (), {})
    debounce = _mod("homeassistant.helpers.debounce")
    debounce.Debouncer = type("Debouncer", (), {})
    helpers.event = event
    helpers.update_coordinator = uc
    helpers.storage = storage
    helpers.debounce = debounce
    ha.helpers = helpers

    util = _mod("homeassistant.util")
    dt = _mod("homeassistant.util.dt")
    dt.utcnow = lambda: None
    dt.as_local = lambda x: x
    dt.as_utc = lambda x: x
    dt.start_of_local_day = lambda: "midnight"
    util.dt = dt
    ha.util = util

    components = _mod("homeassistant.components")
    recorder = _mod("homeassistant.components.recorder")
    recorder.get_instance = lambda hass: None
    rec_stats = _mod("homeassistant.components.recorder.statistics")
    rec_stats.statistics_during_period = lambda *a, **k: {}
    recorder.statistics = rec_stats
    components.recorder = recorder
    ha.components = components

    # Synthetic package tree for the relative imports in coordinator.py.
    for pkg in ("gl", "gl.advisory"):
        m = types.ModuleType(pkg)
        m.__path__ = []
        sys.modules[pkg] = m

    opt = _mod("gl.battery_optimizer")
    opt.BatteryOptimizer = type("BatteryOptimizer", (), {})
    # const.py has no imports at all — load the REAL module so a constant added to
    # coordinator.py's import list can't silently break this test again (a hand-kept
    # stub here went stale on 2026-10-18 and the test failed to import until 2026-12-18).
    c_spec = importlib.util.spec_from_file_location(
        "gl.const", os.path.join(_COMPONENT, "const.py")
    )
    const = importlib.util.module_from_spec(c_spec)
    sys.modules["gl.const"] = const
    c_spec.loader.exec_module(const)
    forecast = _mod("gl.advisory.forecast")
    forecast.FlatLoadForecaster = type("FlatLoadForecaster", (), {})
    forecast.ForecastProvider = type("ForecastProvider", (), {})
    forecast.HourOfDayLoadForecaster = type("HourOfDayLoadForecaster", (), {})
    lh = _mod("gl.advisory.load_history")
    lh.build_hour_of_day_load = lambda *a, **k: None
    planner = _mod("gl.advisory.planner")
    planner.AdvisoryPlanner = type("AdvisoryPlanner", (), {})
    planner._BONUS_VALUE_PER_KWH = 0.0
    tc = _mod("gl.advisory.today_cash")
    tc.async_attach_actual_cash = lambda *a, **k: None
    rates = _mod("gl.advisory.rates")
    rates.PlanRateForecaster = type("PlanRateForecaster", (), {})
    rp = _mod("gl.retailer_plans")
    rp.build_rate_caps = lambda *a, **k: ([], [], {}, {})
    rp.build_conditional_credits = lambda *a, **k: []
    rp.build_rate_card = lambda *a, **k: None
    # plan_calculator imports HA throughout, so it can't be loaded whole — but
    # _consumed_today_kwh only needs energy_unit_divisor, so lift the REAL function out
    # of the source rather than re-implementing its Wh/kWh logic in a stub.
    import ast
    pc_path = os.path.join(_COMPONENT, "plan_calculator.py")
    with open(pc_path, encoding="utf-8") as fh:
        pc_src = fh.read()
    pc = _mod("gl.plan_calculator")
    wanted = {"_ENERGY_DIVISORS", "energy_unit_divisor"}  # the function + its unit table
    found = set()
    for node in ast.parse(pc_src).body:
        names = ({node.name} if isinstance(node, ast.FunctionDef) else
                 {t.id for t in node.targets if isinstance(t, ast.Name)}
                 if isinstance(node, ast.Assign) else set())
        if names & wanted:
            exec(compile("from __future__ import annotations\n"
                         + ast.get_source_segment(pc_src, node), pc_path, "exec"), pc.__dict__)
            found |= names & wanted
    if found != wanted:
        raise RuntimeError(f"plan_calculator.py no longer defines {sorted(wanted - found)}")

    # schedule_grid has zero HA imports by design, so load the REAL module under the
    # synthetic package rather than stubbing it — no behaviour worth faking here.
    sg_spec = importlib.util.spec_from_file_location(
        "gl.schedule_grid", os.path.join(_COMPONENT, "schedule_grid.py")
    )
    sg = importlib.util.module_from_spec(sg_spec)
    sys.modules["gl.schedule_grid"] = sg
    sg_spec.loader.exec_module(sg)

    # advisory/demand.py is import-free too — load the real module.
    dm_spec = importlib.util.spec_from_file_location(
        "gl.advisory.demand", os.path.join(_COMPONENT, "advisory", "demand.py")
    )
    dm = importlib.util.module_from_spec(dm_spec)
    sys.modules["gl.advisory.demand"] = dm
    dm_spec.loader.exec_module(dm)

    # charge_target.py (ad-hoc dated charge target maths) is import-free too — load the
    # real module rather than stub it, same reasoning as schedule_grid/demand above.
    ct_spec = importlib.util.spec_from_file_location(
        "gl.charge_target", os.path.join(_COMPONENT, "charge_target.py")
    )
    ct_mod = importlib.util.module_from_spec(ct_spec)
    sys.modules["gl.charge_target"] = ct_mod
    ct_spec.loader.exec_module(ct_mod)

    # charge_timing_preference.py (Prefer early/No preference/Prefer just-in-time
    # maths) is import-free too — load the real module, same reasoning as
    # charge_target.py above.
    ctp_spec = importlib.util.spec_from_file_location(
        "gl.charge_timing_preference", os.path.join(_COMPONENT, "charge_timing_preference.py")
    )
    ctp_mod = importlib.util.module_from_spec(ctp_spec)
    sys.modules["gl.charge_timing_preference"] = ctp_mod
    ctp_spec.loader.exec_module(ctp_mod)


def _load_coordinator():
    _install_stubs()
    spec = importlib.util.spec_from_file_location(
        "gl.advisory.coordinator",
        os.path.join(_COMPONENT, "advisory", "coordinator.py"),
    )
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "gl.advisory"
    sys.modules["gl.advisory.coordinator"] = module
    spec.loader.exec_module(module)
    return module.AdvisoryCoordinator


AdvisoryCoordinator = _load_coordinator()
# The dedup method is pure (only reads self._deferrable_load_hod), so bind it to a stub.
_subtract = AdvisoryCoordinator.__dict__["_subtract_deferrable_from_load"]


class _Stub:
    def __init__(self, defer_hod):
        self._deferrable_load_hod = defer_hod


# --------------------------------------------------------------------------- tests
def test_dedup_equals_load_minus_deferrable():
    """Result must equal element-wise (load - deferrable) for a normal case."""
    load = [1.0 + 0.1 * h for h in range(24)]           # 1.0 .. 3.3 kWh/hour
    defer = [0.5 if 0 <= h < 6 else 0.2 for h in range(24)]  # EV overnight + steady base
    out = _subtract(_Stub(defer), load)
    expected = [max(0.0, load[h] - defer[h]) for h in range(24)]
    assert out == expected, (out, expected)
    # Total removed energy equals the deferrable total (nothing clamped in this case).
    assert round(sum(load) - sum(out), 6) == round(sum(defer), 6)


def test_dedup_floors_at_zero():
    """When a deferrable device exceeds base load in an hour, the result is floored at 0
    (never negative), matching _subtract_ev_from_load's max(0, ...)."""
    load = [0.3, 0.3, 5.0]
    defer = [1.0, 0.1, 2.0]   # hour 0: 1.0 > 0.3 -> floored to 0
    out = _subtract(_Stub(defer + [0.0] * 21), load)
    assert out[0] == 0.0, out
    assert abs(out[1] - 0.2) < 1e-9, out
    assert abs(out[2] - 3.0) < 1e-9, out
    assert all(v >= 0.0 for v in out)


def test_dedup_no_deferrable_returns_load_unchanged():
    """Empty / all-zero deferrable vector leaves the base load untouched."""
    load = [1.0, 2.0, 3.0]
    assert _subtract(_Stub([]), load) == load
    assert _subtract(_Stub(None), load) == load


def test_dedup_shorter_deferrable_vector_treated_as_zero():
    """A deferrable vector shorter than the load is padded with zeros (no IndexError)."""
    load = [1.0, 1.0, 1.0, 1.0]
    defer = [0.4, 0.4]  # only two hours provided
    out = _subtract(_Stub(defer), load)
    assert out == [0.6, 0.6, 1.0, 1.0], out


def test_deferrable_for_horizon_never_shortens_the_list():
    """Regression for the live 2026-09-19 bug: a device with nothing to schedule today
    (daily_kwh<=0) used to be dropped entirely from _deferrable_for_horizon's output,
    silently shifting every LATER device's position in the optimizer's own arrays
    (DispatchInterval.deferrable_w, ev_soc_status, deferrable_names/...) down by one.
    LoadControlManager/ModulatingLoadController read those arrays back by each
    device's FIXED, config-index-aligned position, with no way to detect a shift —
    found live: Tameeka's Aircon (config index 5, daily_kwh genuinely 0.00 that tick)
    pushed Wattpilot (index 6) one past the end of the resulting 6-long array, so its
    live charge current froze at 0W despite an active ad-hoc charge target needing it
    at full power. The list must always have exactly one entry per input device, in
    the same order, whatever daily_kwh/max_kw happen to be."""
    deferrable_for_horizon = AdvisoryCoordinator.__dict__["_deferrable_for_horizon"]

    class _Bundle:
        start = None
        slot_minutes = 30
        slots = 4

    class _Coord:
        hass = types.SimpleNamespace(data={}, states={})
        entry = types.SimpleNamespace(entry_id="test_entry")
        _deferrable_params = [
            {"sensor_id": "sensor.a", "daily_kwh": 5.0, "max_kw": 2.0, "name": "A"},
            # The inert-today device — this is what used to vanish.
            {"sensor_id": "sensor.b", "daily_kwh": 0.0, "max_kw": 1.0, "name": "B"},
            {"sensor_id": "sensor.c", "daily_kwh": 3.0, "max_kw": 7.0, "name": "C"},
        ]

        def _device_override(self, sensor_id):
            return None

        def _device_bonus_eligible(self, sensor_id):
            return False

        async def _charge_target(self, sensor_id, live_soc_percent):
            return None

        # Real method: with no load-control manager in hass.data it returns max_kw as is.
        _planning_max_kw = AdvisoryCoordinator.__dict__["_planning_max_kw"]

    out = asyncio.run(deferrable_for_horizon(_Coord(), _Bundle()))
    assert len(out) == 3, f"expected all 3 devices to keep their position, got {len(out)}: {out}"
    assert out[0]["sensor_id"] == "sensor.a" and out[0]["daily_kwh"] == 5.0
    assert out[1]["sensor_id"] == "sensor.b" and out[1]["daily_kwh"] == 0.0, (
        "the inert device must still be PRESENT (just contributing nothing), not omitted"
    )
    # The device after the inert one must keep its OWN values, unshifted.
    assert out[2]["sensor_id"] == "sensor.c"
    assert out[2]["daily_kwh"] == 3.0 and out[2]["max_kw"] == 7.0


def test_deferrable_for_horizon_carries_consumed_today_kwh_through():
    """consumed_today_kwh (set by _deferrable_device_params, see
    _consumed_today_kwh) must reach battery_optimizer.py's per-device dict
    unchanged — that's the only path the day-0 ground-truth substitution
    (battery_optimizer._day0_target_kwh, GRIDLENS_CHECKLIST.md 2026-09-24) has
    to know how much a device has already drawn today. A device with no value
    computed (e.g. no sensor_id) must come through as None, not a missing key
    (battery_optimizer.py's dev.get('consumed_today_kwh') relies on the key
    round-tripping to explicit None, same convention as the other optional
    soc_* fields)."""
    deferrable_for_horizon = AdvisoryCoordinator.__dict__["_deferrable_for_horizon"]

    class _Bundle:
        start = None
        slot_minutes = 30
        slots = 4

    class _Coord:
        hass = types.SimpleNamespace(data={}, states={})
        entry = types.SimpleNamespace(entry_id="test_entry")
        _deferrable_params = [
            {"sensor_id": "sensor.a", "daily_kwh": 2.1, "max_kw": 7.7, "name": "A",
             "consumed_today_kwh": 8.9},
            {"sensor_id": "sensor.b", "daily_kwh": 3.0, "max_kw": 1.0, "name": "B"},
        ]

        def _device_override(self, sensor_id):
            return None

        def _device_bonus_eligible(self, sensor_id):
            return False

        async def _charge_target(self, sensor_id, live_soc_percent):
            return None

        # Real method: with no load-control manager in hass.data it returns max_kw as is.
        _planning_max_kw = AdvisoryCoordinator.__dict__["_planning_max_kw"]

    out = asyncio.run(deferrable_for_horizon(_Coord(), _Bundle()))
    assert out[0]["consumed_today_kwh"] == 8.9, out[0]
    assert out[1]["consumed_today_kwh"] is None, out[1]


def test_consumed_today_kwh_sums_usage_and_handles_wh_unit():
    """_consumed_today_kwh (advisory/coordinator.py) sums calc._get_usage_data's
    raw 'change' values since local midnight, applying the same Wh->kWh divisor
    _get_deferrable_data uses for a device whose sensor reports in Wh (e.g. the
    Wattpilot's native totally_charged sensor) — see GRIDLENS_CHECKLIST.md
    2026-09-24."""
    consumed_today_kwh = AdvisoryCoordinator.__dict__["_consumed_today_kwh"]

    class _Calc:
        async def _get_usage_data(self, start, end, sensor_id):
            return [{"timestamp": 1, "value": 3931.0}, {"timestamp": 2, "value": 4090.0}]

    class _State:
        attributes = {"unit_of_measurement": "Wh"}

    class _Coord:
        hass = types.SimpleNamespace(states=types.SimpleNamespace(get=lambda sid: _State()))

    result = asyncio.run(consumed_today_kwh(_Coord(), _Calc(), "sensor.wattpilot"))
    assert abs(result - 8.021) < 1e-6, result  # (3931 + 4090) Wh / 1000


def test_consumed_today_kwh_no_sensor_id_returns_zero():
    consumed_today_kwh = AdvisoryCoordinator.__dict__["_consumed_today_kwh"]

    class _Coord:
        hass = types.SimpleNamespace(states=types.SimpleNamespace(get=lambda sid: None))

    result = asyncio.run(consumed_today_kwh(_Coord(), object(), ""))
    assert result == 0.0, result


def test_consumed_today_kwh_fetch_failure_returns_zero_not_raise():
    """A broken statistics call must never block planning — same 'every failure
    caught' rule the rest of advisory/coordinator.py follows."""
    consumed_today_kwh = AdvisoryCoordinator.__dict__["_consumed_today_kwh"]

    class _Calc:
        async def _get_usage_data(self, start, end, sensor_id):
            raise RuntimeError("recorder unavailable")

    class _Coord:
        hass = types.SimpleNamespace(states=types.SimpleNamespace(get=lambda sid: None))

    result = asyncio.run(consumed_today_kwh(_Coord(), _Calc(), "sensor.x"))
    assert result == 0.0, result


# --------------------------------------------------------------------------- runner
def _run() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except Exception as err:  # noqa: BLE001
            failed += 1
            print(f"FAIL {t.__name__}: {err}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(_run())
