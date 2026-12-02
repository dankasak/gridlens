"""Offline tests for deferrable-load Greedy Consumption.

Covers the real-time override on top of plan-driven load control: turn a device on when
import price is free, or when export is being wasted (export price at or below the user's
Minimum Export Price — $0 when that setting is disabled — plus the household exporting at
least as much as the device draws) — subject to the device's own Greedy Consumption /
Greedy Respects Schedule toggles, always suppressed under a manual override, and folded
into the same debounce as a normal plan-driven transition. No HA or scipy needed (neither
importable in this container).

Run: python3 tests/test_greedy_consumption.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import types
from datetime import datetime, timedelta, timezone

_COMPONENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_T0 = datetime(2026, 7, 31, 12, 0, 0, tzinfo=timezone.utc)  # Friday
_NOW = [_T0]  # mutable "current time" the dt.now()/as_local() stubs read


# ----------------------------------------------------------------- HA / dep stubs
def _install_stubs() -> None:
    def _mod(name: str) -> types.ModuleType:
        m = types.ModuleType(name)
        sys.modules[name] = m
        return m

    ha = _mod("homeassistant")
    core = _mod("homeassistant.core")
    core.HomeAssistant = type("HomeAssistant", (), {})
    core.callback = lambda fn: fn
    ha.core = core

    ce = _mod("homeassistant.config_entries")
    ce.ConfigEntry = type("ConfigEntry", (), {})
    ha.config_entries = ce

    const = _mod("homeassistant.const")
    const.EVENT_HOMEASSISTANT_STOP = "homeassistant_stop"
    ha.const = const

    helpers = _mod("homeassistant.helpers")
    event = _mod("homeassistant.helpers.event")
    event.async_track_time_change = lambda *a, **k: (lambda: None)
    helpers.event = event
    ha.helpers = helpers

    util = _mod("homeassistant.util")
    dt = _mod("homeassistant.util.dt")
    dt.now = lambda: _NOW[0]
    dt.as_local = lambda d: d  # tests use naive local-equivalent datetimes directly
    util.dt = dt
    ha.util = util


def _load(path: str, fqname: str, package: str | None = None) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(fqname, path)
    module = importlib.util.module_from_spec(spec)
    if package is not None:
        module.__package__ = package
    sys.modules[fqname] = module
    spec.loader.exec_module(module)
    return module


def _bootstrap():
    _install_stubs()
    for pkg in ("gl", "gl.inverters", "gl.control"):
        m = types.ModuleType(pkg)
        m.__path__ = []
        sys.modules[pkg] = m
    _load(os.path.join(_COMPONENT, "inverters", "base.py"), "gl.inverters.base",
          package="gl.inverters")
    bc_stub = types.ModuleType("gl.control.battery_controller")
    bc_stub.BatteryController = type("BatteryController", (), {})
    sys.modules["gl.control.battery_controller"] = bc_stub
    # Real dispatch_realism.py — executor.py imports its threshold constants.
    _load(os.path.join(_COMPONENT, "dispatch_realism.py"), "gl.dispatch_realism")
    _load(os.path.join(_COMPONENT, "control", "executor.py"),
          "gl.control.executor", package="gl.control")
    _load(os.path.join(_COMPONENT, "const.py"), "gl.const", package="gl")
    _load(os.path.join(_COMPONENT, "schedule_grid.py"), "gl.schedule_grid", package="gl")
    # Stub entity_lookup (pulls in homeassistant.helpers.entity_registry which we don't stub);
    # the manager only uses it to name the control switch, irrelevant to these tests.
    el_stub = types.ModuleType("gl.entity_lookup")
    el_stub.resolve_device_name = (
        lambda hass, *anchors, dashboard_names=None: next((a for a in anchors if a), None)
    )
    el_stub.resolve_power_sensor = lambda hass, *anchors: None
    sys.modules["gl.entity_lookup"] = el_stub
    # Stub runtime_settings (pulls in homeassistant.helpers.entity_registry, unstubbed).
    # _min_export_price() imports get_live_number from it lazily; returning the passed
    # default reproduces "no number entity registered yet" — the value then comes from
    # entry.data[min_export_price] (0.0 unless a test sets it).
    rs_stub = types.ModuleType("gl.runtime_settings")
    rs_stub.get_live_number = lambda hass, entry_id, suffix, default: default
    sys.modules["gl.runtime_settings"] = rs_stub
    # Real reoptimize.py — only needs the already-stubbed homeassistant.core.HomeAssistant
    # (type hint only) and gl.const, so it loads for real rather than needing a fake.
    _load(os.path.join(_COMPONENT, "reoptimize.py"), "gl.reoptimize", package="gl")
    lc = _load(os.path.join(_COMPONENT, "control", "load_controller.py"),
               "gl.control.load_controller", package="gl.control")
    lcm = _load(os.path.join(_COMPONENT, "control", "load_control_manager.py"),
                "gl.control.load_control_manager", package="gl.control")
    ex = sys.modules["gl.control.executor"]
    const = sys.modules["gl.const"]
    return (lc.DeferrableLoadController, lcm.LoadControlManager, ex.DispatchInterval,
            const.DOMAIN)


DeferrableLoadController, LoadControlManager, DispatchInterval, DOMAIN = _bootstrap()
from gl.inverters.base import BatteryAction  # noqa: E402  (loaded above)


# ----------------------------------------------------------------- fakes
class FakeState:
    def __init__(self, state, attrs=None):
        self.state = state
        self.attributes = attrs or {}


class FakeStates:
    def __init__(self):
        self._d = {}

    def get(self, eid):
        return self._d.get(eid)

    def set(self, eid, state, attrs=None):
        self._d[eid] = FakeState(state, attrs)


class FakeServices:
    def __init__(self):
        self.calls = []
        self.fail = False

    async def async_call(self, domain, service, data, blocking=False):
        if self.fail:
            raise RuntimeError("service boom")
        eid = data.get("entity_id")
        self.calls.append((domain, service, eid))


class FakeBus:
    def __init__(self):
        self.listeners = []

    def async_listen_once(self, event, cb):
        self.listeners.append((event, cb))


class FakeHass:
    def __init__(self):
        self.states = FakeStates()
        self.services = FakeServices()
        self.bus = FakeBus()
        self.data = {}


class FakeEntry:
    def __init__(self, data):
        self.data = data
        self.entry_id = "e1"


class FakeScheduleStore:
    """Stand-in for DeferrableScheduleStore: async_get(sensor_id) -> stored week or None."""

    def __init__(self, weeks: dict | None = None):
        self._weeks = weeks or {}

    async def async_get(self, sensor_id: str):
        return self._weeks.get(sensor_id)


def _turn_ons(hass):
    return [c for c in hass.services.calls if c[1] == "turn_on"]


def _turn_offs(hass):
    return [c for c in hass.services.calls if c[1] == "turn_off"]


def _run_async(coro):
    asyncio.new_event_loop().run_until_complete(coro())


# ----------------------------------------------------------------- controller-level tests
async def _run_greedy_import_free_turns_on():
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0)
    c.set_greedy(True)
    # Plan wants it OFF (planned_w=0), but import is free -> greedy turns it on anyway.
    await c.apply(0.0, _T0, import_rate=0.0)
    assert len(_turn_ons(hass)) == 1
    assert c._note.endswith("_greedy")


async def _run_greedy_export_surplus_turns_on():
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0)
    c.set_greedy(True)
    # Exporting 3000W (>= 2000W device draw) at a $0 export price -> free to run.
    await c.apply(0.0, _T0, import_rate=0.5, export_rate=0.0, grid_power_w=-3000.0)
    assert len(_turn_ons(hass)) == 1


async def _run_greedy_export_insufficient_no_effect():
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0)
    c.set_greedy(True)
    # Only exporting 1000W (< 2000W device draw) -> would create new import, no greedy.
    await c.apply(0.0, _T0, import_rate=0.5, export_rate=0.0, grid_power_w=-1000.0)
    assert len(_turn_ons(hass)) == 0


async def _run_greedy_export_below_floor_turns_on():
    """Condition #2's price bar is the user's Minimum Export Price, not a hard $0
    (2026-09-11). Exporting 3 kW (>= 2 kW draw) at 3c while the floor is 5c -> that
    export isn't worth selling to this user, so greedy soaks it."""
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0)
    c.set_greedy(True)
    await c.apply(0.0, _T0, import_rate=0.5, export_rate=0.03, grid_power_w=-3000.0,
                  min_export_price=0.05)
    assert len(_turn_ons(hass)) == 1
    assert c.status()["greedy_reason"] == "export_surplus"


async def _run_greedy_export_below_floor_disabled_by_default():
    """Floor at its 0 default -> the condition is exactly the old `export_rate <= $0`,
    so a priced 3c export does nothing even with plenty of spill."""
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0)
    c.set_greedy(True)
    await c.apply(0.0, _T0, import_rate=0.5, export_rate=0.03, grid_power_w=-9000.0)
    assert len(_turn_ons(hass)) == 0


async def _run_greedy_export_above_floor_no_effect():
    """Export ABOVE the floor (8c > 5c) is worth selling -> no greedy soak."""
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0)
    c.set_greedy(True)
    await c.apply(0.0, _T0, import_rate=0.5, export_rate=0.08, grid_power_w=-9000.0,
                  min_export_price=0.05)
    assert len(_turn_ons(hass)) == 0


async def _run_greedy_below_floor_still_needs_power_cover():
    """The price bar widened; the POWER safety check did not. Only 1 kW of export vs a
    2 kW draw would still create real import, so the below-floor rate can't fire it."""
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0)
    c.set_greedy(True)
    await c.apply(0.0, _T0, import_rate=0.5, export_rate=0.03, grid_power_w=-1000.0,
                  min_export_price=0.05)
    assert len(_turn_ons(hass)) == 0


async def _run_greedy_disabled_no_effect():
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0)
    # Greedy never enabled (default False) -> conditions are true but no effect.
    await c.apply(0.0, _T0, import_rate=0.0, export_rate=0.0, grid_power_w=-5000.0)
    assert len(_turn_ons(hass)) == 0


async def _run_greedy_none_inputs_fail_closed():
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0)
    c.set_greedy(True)
    await c.apply(0.0, _T0)  # all rate/power inputs default None
    assert len(_turn_ons(hass)) == 0


async def _run_greedy_respects_schedule_suppresses():
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0)
    c.set_greedy(True)
    c.set_greedy_respects_schedule(True)
    # Free import, but the schedule says this device isn't allowed to run right now.
    await c.apply(0.0, _T0, import_rate=0.0, schedule_allows=False)
    assert len(_turn_ons(hass)) == 0


async def _run_greedy_ignores_schedule_when_flag_off():
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0)
    c.set_greedy(True)
    # greedy_respects_schedule left False (default) -> schedule_allows=False is ignored.
    await c.apply(0.0, _T0, import_rate=0.0, schedule_allows=False)
    assert len(_turn_ons(hass)) == 1


async def _run_override_suppresses_greedy():
    hass = FakeHass()
    hass.states.set("switch.x", "on")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0)
    c.set_greedy(True)
    await c.set_override(False, _T0)  # Force Off
    n_before = len(hass.services.calls)
    await c.apply(0.0, _T0 + timedelta(minutes=1), import_rate=0.0)
    assert len(hass.services.calls) == n_before  # greedy never evaluated under override


async def _run_greedy_honours_debounce():
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0,
                                  min_on_seconds=900, min_off_seconds=900,
                                  greedy_min_off_seconds=900)
    await c.apply(0.0, _T0)  # establish off at t0 (first tick)
    c.set_greedy(True)
    # Free import shows up 5 min later -> wants on, but greedy_min_off (15min here) not elapsed.
    await c.apply(0.0, _T0 + timedelta(minutes=5), import_rate=0.0)
    assert len(_turn_ons(hass)) == 0
    assert "hold" in c._note
    await c.apply(0.0, _T0 + timedelta(minutes=15), import_rate=0.0)
    assert len(_turn_ons(hass)) == 1


async def _run_greedy_short_min_off_default():
    """Greedy turn-on uses the shorter greedy_min_off (5 min), plan flips keep 15."""
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0)
    await c.apply(0.0, _T0)
    c.set_greedy(True)
    await c.apply(0.0, _T0 + timedelta(minutes=3), import_rate=0.0)
    assert len(_turn_ons(hass)) == 0          # <5 min: still held
    await c.apply(0.0, _T0 + timedelta(minutes=5), import_rate=0.0)
    assert len(_turn_ons(hass)) == 1          # 5 min: greedy may restart


async def _run_greedy_off_delay_rides_through_dip():
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0,
                                  min_on_seconds=0, min_off_seconds=0)
    c.set_greedy(True)
    surplus = dict(import_rate=0.5, export_rate=0.0)
    await c.apply(0.0, _T0, grid_power_w=-3000.0, **surplus)    # greedy on
    assert len(_turn_ons(hass)) == 1
    hass.states.set("switch.x", "on")
    # Dip: importing 1.5kW -> 2000-1500-150=350W < half-bar 1000W, no surplus.
    for m in (5, 10):
        await c.apply(0.0, _T0 + timedelta(minutes=m), device_w=2000.0, grid_power_w=1500.0, **surplus)
        assert len(_turn_offs(hass)) == 0, m
        assert c.status()["greedy_reason"] == "export_surplus"
    # Recovery resets the timer...
    await c.apply(0.0, _T0 + timedelta(minutes=15), device_w=2000.0, grid_power_w=-1500.0, **surplus)
    await c.apply(0.0, _T0 + timedelta(minutes=20), device_w=2000.0, grid_power_w=1500.0, **surplus)
    await c.apply(0.0, _T0 + timedelta(minutes=30), device_w=2000.0, grid_power_w=1500.0, **surplus)
    assert len(_turn_offs(hass)) == 0
    # ...a sustained 15-min loss finally turns it off.
    await c.apply(0.0, _T0 + timedelta(minutes=35), device_w=2000.0, grid_power_w=1500.0, **surplus)
    assert len(_turn_offs(hass)) == 1


async def _run_greedy_holding_bar_is_half():
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0,
                                  min_on_seconds=0, min_off_seconds=0, greedy_off_delay_seconds=0)
    c.set_greedy(True)
    surplus = dict(import_rate=0.5, export_rate=0.0)
    await c.apply(0.0, _T0, grid_power_w=-3000.0, **surplus)
    hass.states.set("switch.x", "on")
    # Running at 2000W, grid import 500W -> exporting_w = 2000-500-150 = 1350 >= 1000 (half).
    await c.apply(0.0, _T0 + timedelta(minutes=5), device_w=2000.0, grid_power_w=500.0, **surplus)
    assert len(_turn_offs(hass)) == 0


async def _run_plan_off_not_delayed_by_greedy_hold():
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0,
                                  min_on_seconds=0, min_off_seconds=0)
    c.set_greedy(True)
    await c.apply(0.0, _T0, import_rate=0.5, export_rate=0.0, grid_power_w=-3000.0)
    hass.states.set("switch.x", "on")
    await c.set_override(False, _T0 + timedelta(minutes=1))
    assert len(_turn_offs(hass)) == 1          # override off is immediate


def test_status_reports_greedy_state():
    hass = FakeHass()
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0)
    assert c.status()["greedy"] is False
    assert c.status()["greedy_respects_schedule"] is False
    assert c.status()["greedy_forecast_surplus"] is False
    c.set_greedy(True)
    c.set_greedy_respects_schedule(True)
    c.set_greedy_forecast_surplus(True)
    assert c.status()["greedy"] is True
    assert c.status()["greedy_respects_schedule"] is True
    assert c.status()["greedy_forecast_surplus"] is True


# --------------------------------------------------- forecast-surplus (controller level)
async def _run_status_reports_greedy_reason():
    """status() names WHICH condition fired — the whole point of the observability
    layer, since a greedy "on" is otherwise indistinguishable from a plan-driven one.
    (A third condition, forecast-surplus, used to report itself here too; it was cut
    over to the LP's own bonus mechanism 2026-11-01 — see
    LoadControlManager._bonus_attribution, tested in test_modulating_load_control.py /
    test_greedy_energy.py's manager-level coverage instead of here.)"""
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0,
                                 min_on_seconds=0, min_off_seconds=0,
                                 greedy_off_delay_seconds=0)
    c.set_greedy(True)
    assert c.status()["greedy_reason"] is None

    await c.apply(0.0, _T0, import_rate=0.0)
    assert c.status()["greedy_reason"] == "import_free"

    await c.apply(0.0, _T0, import_rate=0.5, export_rate=0.0, grid_power_w=-3000.0)
    assert c.status()["greedy_reason"] == "export_surplus"

    # Nothing free -> reason clears.
    await c.apply(0.0, _T0, import_rate=0.5, export_rate=0.05, grid_power_w=500.0)
    st = c.status()
    assert st["greedy_reason"] is None
    assert st["greedy_blocked"] is None


async def _run_greedy_reason_cleared_when_plan_already_wants_on():
    """Regression (2026-08-31): a device the plan alone would have run this slot must not
    get its consumption tagged greedy just because a greedy condition also happened to
    match — e.g. an EV charger already inside its scheduled plan window, that would have
    charged at this rate with or without any spare solar. Before the fix, `greedy_reason`
    (and so GreedyEnergyTracker's attribution, and the "_greedy" note tag) was set purely
    from whether a condition matched, with no check that the plan was going to run the
    device regardless."""
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0,
                                 min_on_seconds=0, min_off_seconds=0)
    c.set_greedy(True)

    # Plan alone already wants this device on (planned_w clears the on-threshold) AND
    # import is free -> greedy condition #1 matches too, but isn't why it's running.
    await c.apply(2000.0, _T0, import_rate=0.0)
    st = c.status()
    assert st["commanded"] == "on"
    assert st["greedy_reason"] is None
    assert "_greedy" not in st["note"]

    # Same free-import condition, but now the plan does NOT want it on -> greedy really is
    # the reason, and must still be reported (the fix must not over-suppress).
    c2 = DeferrableLoadController(hass, name="Y", switch_entity_id="switch.x", max_w=2000.0,
                                  min_on_seconds=0, min_off_seconds=0)
    c2.set_greedy(True)
    await c2.apply(0.0, _T0, import_rate=0.0)
    st2 = c2.status()
    assert st2["commanded"] == "on"
    assert st2["greedy_reason"] == "import_free"
    assert "_greedy" in st2["note"]


async def _run_status_reports_greedy_blocked():
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0,
                                 min_on_seconds=0, min_off_seconds=0)
    c.set_greedy(True)
    c.set_greedy_respects_schedule(True)
    await c.apply(0.0, _T0, import_rate=0.0, schedule_allows=False)
    assert c.status()["greedy_blocked"] == "schedule"
    assert c.status()["greedy_reason"] is None
    # Back inside the window -> blocked clears and the reason appears.
    await c.apply(0.0, _T0, import_rate=0.0, schedule_allows=True)
    assert c.status()["greedy_blocked"] is None
    assert c.status()["greedy_reason"] == "import_free"
    # A manual override stops greedy being evaluated at all — the published reason must
    # not go stale and keep claiming greedy is why the device is on.
    await c.set_override(True, _T0)
    await c.apply(0.0, _T0, import_rate=0.0)
    assert c.status()["greedy_reason"] is None
    assert c.status()["greedy_blocked"] == "override"


async def _run_status_reports_no_grid_power_block():
    """The regression this exists for (2026-08-28): the house was spilling ~5 kW at a $0
    export price with a 1.9 kW EV charger sitting off, because no grid power sensor was
    configured — so greedy's export-surplus condition could never be judged. Nothing
    recorded that, and the card reported "armed, waiting for free energy", which reads as
    "no surplus yet" rather than "cannot see one". The block reason is the only signal
    distinguishing the two."""
    hass = FakeHass()
    hass.states.set("switch.x", "off")
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0,
                                 min_on_seconds=0, min_off_seconds=0,
                                 greedy_min_off_seconds=0)
    c.set_greedy(True)
    # Export is free, but there is no grid reading at all.
    await c.apply(0.0, _T0, export_rate=0.0, grid_power_w=None)
    assert len(_turn_ons(hass)) == 0
    assert c.status()["greedy_blocked"] == "no_grid_power"
    assert c.status()["greedy_reason"] is None
    # Same slot, grid reading now available and spilling more than the device draws ->
    # the block clears and the condition fires.
    await c.apply(0.0, _T0, export_rate=0.0, grid_power_w=-5000.0)
    assert c.status()["greedy_blocked"] is None
    assert c.status()["greedy_reason"] == "export_surplus"
    assert len(_turn_ons(hass)) == 1


def test_surplus_bar_scales_with_covered_span():
    hass = FakeHass()
    c = DeferrableLoadController(hass, name="X", switch_entity_id="switch.x", max_w=2000.0)
    assert c.forecast_surplus_needed_kwh(4.0) == 8.0
    assert c.forecast_surplus_needed_kwh(2.5) == 5.0
    assert c.forecast_surplus_needed_kwh(0.0) == 0.0


# ----------------------------------------------------------------- manager-level tests
def _mgr(extra_data=None, grid_power_sensor=""):
    hass = FakeHass()
    hass.states.set("switch.pool", "off")
    data = {
        "deferrable_load_sensors": ["sensor.pool"],
        "deferrable_load_max_kw": [2.0],
        "deferrable_load_switches": ["switch.pool"],
    }
    if grid_power_sensor:
        data["grid_power_sensor"] = grid_power_sensor
    if extra_data:
        data.update(extra_data)
    m = LoadControlManager(hass, FakeEntry(data))
    return m, hass


def test_manager_set_greedy_roundtrip():
    m, _hass = _mgr()

    async def go():
        assert m.is_greedy(0) is False
        ok = await m.set_greedy(0, True)
        assert ok is True
        assert m.is_greedy(0) is True
        assert m.is_greedy_respects_schedule(0) is False
        ok2 = await m.set_greedy_respects_schedule(0, True)
        assert ok2 is True
        assert m.is_greedy_respects_schedule(0) is True
        # Unknown index fails harmlessly.
        assert await m.set_greedy(99, True) is False
        assert m.is_greedy(99) is False

    _run_async(go)


def test_manager_reads_grid_power_sensor():
    m, hass = _mgr(grid_power_sensor="sensor.grid_power")
    assert m._read_grid_power_w() is None  # not set yet
    hass.states.set("sensor.grid_power", "-3200.5")
    assert m._read_grid_power_w() == -3200.5
    hass.states.set("sensor.grid_power", "unavailable")
    assert m._read_grid_power_w() is None
    hass.states.set("sensor.grid_power", "not_a_number")
    assert m._read_grid_power_w() is None


def test_manager_no_grid_power_sensor_configured():
    m, _hass = _mgr()  # grid_power_sensor left unset
    assert m._read_grid_power_w() is None


def test_manager_min_export_price():
    # Unset -> 0.0 (disabled), so greedy's export bar stays at "<= $0".
    m, _hass = _mgr()
    assert m._min_export_price() == 0.0
    # entry.data holds the pre-entity fallback, in c/kWh; _min_export_price returns $/kWh.
    # (The stubbed get_live_number returns this default, standing in for "no number entity
    # registered yet".)
    m2, _hass2 = _mgr(extra_data={"min_export_price": 5.0})
    assert abs(m2._min_export_price() - 0.05) < 1e-9


def test_manager_ac_output_headroom_unconfigured():
    # No max_ac_output_kw at all (the common case) -> None, a pure no-op — never mistaken
    # for "0 W of headroom", which would incorrectly block every forecast-surplus device.
    m, _hass = _mgr()
    assert m._ac_output_headroom_w() is None
    # Explicit 0 (the config-flow default) means the same thing: unset.
    m2, _hass2 = _mgr(extra_data={"max_ac_output_kw": 0.0})
    assert m2._ac_output_headroom_w() is None


def test_manager_ac_output_headroom_reads_load_and_grid_sensors():
    # A configured ceiling (10 kW, matching the household's own Sigenergy plant) needs
    # both load and grid power to compute live plant output.
    m, hass = _mgr(extra_data={
        "max_ac_output_kw": 10.0,
        "load_power_sensor": "sensor.load_power",
        "grid_power_sensor": "sensor.grid_power",
    })
    # Configured but nothing readable yet -> fails CLOSED (0.0, not None): a real ceiling
    # the household told GridLens about must not be silently ignored on a sensor blip.
    assert m._ac_output_headroom_w() == 0.0
    # Load already 3.5kW over the ~10 kW cap found on this household's own Sigenergy
    # install (GRIDLENS_CHECKLIST.md, 2026-09-12), backfilled by grid import -> NEGATIVE
    # headroom (fixed 2026-09-13: netting the live import out of load_w before comparing
    # to the cap hid this overshoot as a false-safe 0.0, which is exactly what let a
    # device's setpoint freeze mid-overshoot instead of being pulled back down).
    hass.states.set("sensor.load_power", "13500")
    hass.states.set("sensor.grid_power", "3500")  # importing
    assert m._ac_output_headroom_w() == -3500.0  # 10000 - 13500 = -3500
    # Plant comfortably under the cap -> full remaining headroom.
    hass.states.set("sensor.load_power", "4000")
    hass.states.set("sensor.grid_power", "0")
    assert m._ac_output_headroom_w() == 6000.0
    # Load over the cap with grid_w exactly 0 (not importing) is physically
    # inconsistent, but exercises the non-importing branch's own floor at zero — the
    # negative-headroom fix above only applies once grid_w > 0.
    hass.states.set("sensor.load_power", "15000")
    hass.states.set("sensor.grid_power", "0")
    assert m._ac_output_headroom_w() == 0.0
    # A sensor going unavailable again -> back to failing closed at 0.0.
    hass.states.set("sensor.grid_power", "unavailable")
    assert m._ac_output_headroom_w() == 0.0
    # EXPORTING right at the plant's own production limit (found live 2026-09-12, hours
    # after the ceiling fix above shipped: household exporting ~3.4kW, PV essentially at
    # the plant's cap, and this clamp throttled a legitimately-surplus-soaking Wattpilot
    # DOWN because "plant output" alone looked maxed). Redirecting the exported power to
    # a load costs the plant nothing extra to produce -> it must be credited back, not
    # treated as already spoken for.
    hass.states.set("sensor.load_power", "6540")
    hass.states.set("sensor.grid_power", "-3385")  # exporting
    # (cap - plant_output) + export = (10000 - (6540 - -3385)) + 3385 = 75 + 3385 = 3460
    assert abs(m._ac_output_headroom_w() - 3460.0) < 1e-6
    # Comfortably exporting well below the cap -> the full export is redirectable, on top
    # of genuine spare capacity.
    hass.states.set("sensor.load_power", "2000")
    hass.states.set("sensor.grid_power", "-5000")  # exporting 5kW
    # (10000 - (2000 - -5000)) + 5000 = 3000 + 5000 = 8000
    assert m._ac_output_headroom_w() == 8000.0


def test_manager_ac_output_headroom_no_sensors_configured():
    # Ceiling configured, but neither load nor grid power sensor set (an install that
    # knows its inverter's rating but hasn't wired the general sensors) -> fails closed,
    # same discipline as an unreadable sensor.
    m, _hass = _mgr(extra_data={"max_ac_output_kw": 10.0})
    assert m._ac_output_headroom_w() == 0.0


def test_manager_schedule_default_unrestricted():
    # No stored weekly grid painted yet — the device is unrestricted (any hour) rather
    # than falling back to a static config spec (that field was removed 2026-08-02; the
    # dashboard schedule card is the only place an availability window is set now).
    m, _hass = _mgr()

    async def go():
        assert await m._schedule_allows_now(0, _T0) is True
        assert await m._schedule_allows_now(0, _T0.replace(hour=20)) is True

    _run_async(go)


def test_manager_schedule_store_restricts_hours():
    # A stored weekly grid (painted on the dashboard schedule card) is honored even
    # though the no-schedule default is unrestricted — hours left off actually block.
    week_9_to_17 = [[1 if 18 <= s < 34 else 0 for s in range(48)] for _ in range(7)]
    m, hass = _mgr()
    hass.data[DOMAIN] = {f"{m.entry.entry_id}_deferrable_schedules":
                         FakeScheduleStore({"sensor.pool": week_9_to_17})}

    async def go():
        # _T0 is Friday 12:00 UTC-as-local -> inside 9-17.
        assert await m._schedule_allows_now(0, _T0) is True
        # 20:00 same day -> outside 9-17.
        assert await m._schedule_allows_now(0, _T0.replace(hour=20)) is False

    _run_async(go)


def _slots(specs, start=None, minutes=30):
    """Build a plan of consecutive `minutes`-long slots from
    (import_rate, export_rate, total_export_w[, deferrable_w[, action, power_w]]) tuples.
    action defaults to SELF_USE (never a reservation) and power_w to 0.0."""
    t = start or _T0
    out = []
    for j, spec in enumerate(specs):
        imp, exp, tot_exp = spec[0], spec[1], spec[2]
        dev = spec[3] if len(spec) > 3 else 0.0
        action = spec[4] if len(spec) > 4 else BatteryAction.SELF_USE
        power_w = spec[5] if len(spec) > 5 else 0.0
        out.append(DispatchInterval(
            start=t + timedelta(minutes=j * minutes), action=action, power_w=power_w,
            import_rate=imp, export_rate=exp, total_export_w=tot_exp, deferrable_w=[dev],
        ))
    return out


def test_manager_greedy_forecast_surplus_roundtrip():
    m, _hass = _mgr()

    async def go():
        assert m.is_greedy_forecast_surplus(0) is False
        assert await m.set_greedy_forecast_surplus(0, True) is True
        assert m.is_greedy_forecast_surplus(0) is True
        assert await m.set_greedy_forecast_surplus(99, True) is False
        assert m.is_greedy_forecast_surplus(99) is False

    _run_async(go)


def test_manager_notify_on_every_tick():
    """The control switch entity's state listener fires on every tick, not just on user
    actions (2026-09-11) — so the Load Control card shows live greedy state instead of
    whatever it read at startup."""
    m, hass = _mgr()
    fired = [0]
    m.set_state_listener(0, lambda: fired.__setitem__(0, fired[0] + 1))

    async def go():
        _NOW[0] = _T0
        m.set_plan(_slots([(0.3, 0.3, 0.0)] * 8, start=_T0 - timedelta(minutes=1)),
                   updated_at=_T0)
        await m.set_entitled(True)
        await m.enable(0)
        before = fired[0]
        await m._tick_device(0, _T0 + timedelta(minutes=16))
        assert fired[0] > before  # tick pushed a fresh state, no override touched

    _run_async(go)


async def _run_manager_end_to_end_greedy_tick():
    """Full integration: a device the LP wants OFF still gets switched on by a live
    free-import-price tick, once entitled/enabled/greedy are all set."""
    m, hass = _mgr()
    _NOW[0] = _T0
    plan = [DispatchInterval(start=_T0 - timedelta(minutes=1), action=BatteryAction.SELF_USE,
                              deferrable_w=[0.0], import_rate=0.0, export_rate=0.6)]
    m.set_plan(plan, updated_at=_T0)
    await m.set_entitled(True)
    await m.enable(0)  # first enable tick: plan wants off, no greedy yet -> no turn_on
    assert len(_turn_ons(hass)) == 0
    await m.set_greedy(0, True)
    # Past the default 15-min min-off debounce, so the greedy-triggered "on" isn't held.
    later = _T0 + timedelta(minutes=16)
    await m._tick_device(0, later)
    assert len(_turn_ons(hass)) == 1


async def _run_manager_end_to_end_below_floor_export_tick():
    """Full integration for the 2026-09-11 change: import is priced and export is priced
    at 3c, but the user's Minimum Export Price is 5c, so the below-floor spill is "wasted"
    and the pool pump (LP wants it OFF) is switched on off a real tick."""
    m, hass = _mgr(grid_power_sensor="sensor.grid_power",
                   extra_data={"min_export_price": 5.0})  # c/kWh
    _NOW[0] = _T0
    hass.states.set("sensor.grid_power", "-4000")  # exporting 4 kW, > the 2 kW pump
    plan = [DispatchInterval(start=_T0 - timedelta(minutes=1), action=BatteryAction.SELF_USE,
                              deferrable_w=[0.0], import_rate=0.35, export_rate=0.03)]
    m.set_plan(plan, updated_at=_T0)
    await m.set_entitled(True)
    await m.enable(0)
    assert len(_turn_ons(hass)) == 0
    await m.set_greedy(0, True)
    later = _T0 + timedelta(minutes=16)  # past the 15-min min-off debounce
    await m._tick_device(0, later)
    assert len(_turn_ons(hass)) == 1
    assert m.controllers[0].status()["greedy_reason"] == "export_surplus"

    # Same tick, floor left at its 0 default -> priced 3c export, nothing wasted, no run.
    m2, hass2 = _mgr(grid_power_sensor="sensor.grid_power")
    _NOW[0] = _T0
    hass2.states.set("sensor.grid_power", "-4000")
    m2.set_plan([DispatchInterval(start=_T0 - timedelta(minutes=1),
                                  action=BatteryAction.SELF_USE, deferrable_w=[0.0],
                                  import_rate=0.35, export_rate=0.03)], updated_at=_T0)
    await m2.set_entitled(True)
    await m2.enable(0)
    await m2.set_greedy(0, True)
    await m2._tick_device(0, _T0 + timedelta(minutes=16))
    assert len(_turn_ons(hass2)) == 0


async def _run_manager_battery_priority_blocks_export_surplus():
    """2026-11-05 fix: the home battery sitting idle at its floor (0 W, neither charging
    nor discharging) must block the export-surplus condition exactly like a missing grid
    reading does — this is the state the household's Wattpilot incident was found in
    (battery pinned at 10-15% SOC for two hours while the live grid reading, read alone,
    still looked like it had surplus to give away)."""
    m, hass = _mgr(grid_power_sensor="sensor.grid_power", extra_data={
        "min_export_price": 5.0,
        "battery_soc_sensor": "sensor.battery_soc",
        "battery_charge_power_sensor": "sensor.battery_charge_w",
        "battery_min_soc": 10.0,
    })
    _NOW[0] = _T0
    hass.states.set("sensor.grid_power", "-4000")  # looks like 4 kW of spare export
    hass.states.set("sensor.battery_soc", "12")     # at/near the 10% floor
    hass.states.set("sensor.battery_charge_w", "0")  # idle — not actually using any of it
    plan = [DispatchInterval(start=_T0 - timedelta(minutes=1), action=BatteryAction.SELF_USE,
                              deferrable_w=[0.0], import_rate=0.35, export_rate=0.03)]
    m.set_plan(plan, updated_at=_T0)
    await m.set_entitled(True)
    await m.enable(0)
    await m.set_greedy(0, True)
    later = _T0 + timedelta(minutes=16)
    await m._tick_device(0, later)
    assert len(_turn_ons(hass)) == 0
    assert m.controllers[0].status()["greedy_blocked"] == "battery_priority"

    # Same scene, but the battery is actually charging well above the floor -> no longer
    # "needs priority", export-surplus fires exactly as it did before this fix.
    m2, hass2 = _mgr(grid_power_sensor="sensor.grid_power", extra_data={
        "min_export_price": 5.0,
        "battery_soc_sensor": "sensor.battery_soc",
        "battery_charge_power_sensor": "sensor.battery_charge_w",
        "battery_min_soc": 10.0,
    })
    _NOW[0] = _T0
    hass2.states.set("sensor.grid_power", "-4000")
    hass2.states.set("sensor.battery_soc", "12")
    hass2.states.set("sensor.battery_charge_w", "2000")  # genuinely soaking solar
    m2.set_plan(plan, updated_at=_T0)
    await m2.set_entitled(True)
    await m2.enable(0)
    await m2.set_greedy(0, True)
    await m2._tick_device(0, later)
    assert len(_turn_ons(hass2)) == 1
    assert m2.controllers[0].status()["greedy_reason"] == "export_surplus"

    # And with no battery sensors configured at all (the common no-battery install),
    # behaviour is unchanged — fails open, exactly like before this fix.
    m3, hass3 = _mgr(grid_power_sensor="sensor.grid_power", extra_data={"min_export_price": 5.0})
    _NOW[0] = _T0
    hass3.states.set("sensor.grid_power", "-4000")
    m3.set_plan(plan, updated_at=_T0)
    await m3.set_entitled(True)
    await m3.enable(0)
    await m3.set_greedy(0, True)
    await m3._tick_device(0, later)
    assert len(_turn_ons(hass3)) == 1


if __name__ == "__main__":
    tests = [
        ("greedy_import_free_turns_on", lambda: _run_async(_run_greedy_import_free_turns_on)),
        ("greedy_export_surplus_turns_on", lambda: _run_async(_run_greedy_export_surplus_turns_on)),
        ("greedy_export_insufficient_no_effect", lambda: _run_async(_run_greedy_export_insufficient_no_effect)),
        ("greedy_export_below_floor_turns_on", lambda: _run_async(_run_greedy_export_below_floor_turns_on)),
        ("greedy_export_below_floor_disabled_by_default", lambda: _run_async(_run_greedy_export_below_floor_disabled_by_default)),
        ("greedy_export_above_floor_no_effect", lambda: _run_async(_run_greedy_export_above_floor_no_effect)),
        ("greedy_below_floor_still_needs_power_cover", lambda: _run_async(_run_greedy_below_floor_still_needs_power_cover)),
        ("greedy_disabled_no_effect", lambda: _run_async(_run_greedy_disabled_no_effect)),
        ("greedy_none_inputs_fail_closed", lambda: _run_async(_run_greedy_none_inputs_fail_closed)),
        ("greedy_respects_schedule_suppresses", lambda: _run_async(_run_greedy_respects_schedule_suppresses)),
        ("greedy_ignores_schedule_when_flag_off", lambda: _run_async(_run_greedy_ignores_schedule_when_flag_off)),
        ("override_suppresses_greedy", lambda: _run_async(_run_override_suppresses_greedy)),
        ("greedy_honours_debounce", lambda: _run_async(_run_greedy_honours_debounce)),
        ("greedy_short_min_off_default", lambda: _run_async(_run_greedy_short_min_off_default)),
        ("greedy_off_delay_rides_through_dip", lambda: _run_async(_run_greedy_off_delay_rides_through_dip)),
        ("greedy_holding_bar_is_half", lambda: _run_async(_run_greedy_holding_bar_is_half)),
        ("plan_off_not_delayed_by_greedy_hold", lambda: _run_async(_run_plan_off_not_delayed_by_greedy_hold)),
        ("status_reports_greedy_state", test_status_reports_greedy_state),
        ("surplus_bar_scales_with_covered_span", test_surplus_bar_scales_with_covered_span),
        ("status_reports_greedy_reason", lambda: _run_async(_run_status_reports_greedy_reason)),
        ("greedy_reason_cleared_when_plan_already_wants_on", lambda: _run_async(_run_greedy_reason_cleared_when_plan_already_wants_on)),
        ("status_reports_greedy_blocked", lambda: _run_async(_run_status_reports_greedy_blocked)),
        ("status_reports_no_grid_power_block", lambda: _run_async(_run_status_reports_no_grid_power_block)),
        ("manager_set_greedy_roundtrip", test_manager_set_greedy_roundtrip),
        ("manager_reads_grid_power_sensor", test_manager_reads_grid_power_sensor),
        ("manager_no_grid_power_sensor_configured", test_manager_no_grid_power_sensor_configured),
        ("manager_min_export_price", test_manager_min_export_price),
        ("manager_ac_output_headroom_unconfigured", test_manager_ac_output_headroom_unconfigured),
        ("manager_ac_output_headroom_reads_load_and_grid_sensors", test_manager_ac_output_headroom_reads_load_and_grid_sensors),
        ("manager_ac_output_headroom_no_sensors_configured", test_manager_ac_output_headroom_no_sensors_configured),
        ("manager_schedule_default_unrestricted", test_manager_schedule_default_unrestricted),
        ("manager_schedule_store_restricts_hours", test_manager_schedule_store_restricts_hours),
        ("manager_greedy_forecast_surplus_roundtrip", test_manager_greedy_forecast_surplus_roundtrip),
        ("manager_notify_on_every_tick", test_manager_notify_on_every_tick),
        ("manager_end_to_end_greedy_tick", lambda: _run_async(_run_manager_end_to_end_greedy_tick)),
        ("manager_end_to_end_below_floor_export_tick", lambda: _run_async(_run_manager_end_to_end_below_floor_export_tick)),
        ("manager_battery_priority_blocks_export_surplus", lambda: _run_async(_run_manager_battery_priority_blocks_export_surplus)),
    ]
    passed = 0
    for name, fn in tests:
        try:
            fn()
        except Exception as err:  # noqa: BLE001
            print(f"FAIL {name}: {err}")
            raise
        print(f"ok   {name}")
        passed += 1
    print(f"\n{passed}/{len(tests)} passed")
