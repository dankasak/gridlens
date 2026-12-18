"""Offline tests: a SOC-guardrail refusal is not a "battery control not responding" fault.

Regression for 2026-11-27: a user's "force charge" override kept running after the
battery reached 100%. BatteryController correctly refused each tick (SOC >= cutoff) and
held self-consumption, but ScheduleExecutor counted every refusal as an apply failure and
raised the "Grid Lens: battery control not responding" notification, so a healthy
inverter got power-cycled. Uses the real BatteryController + ScheduleExecutor with a fake
driver; no HA needed.

Run: python3 tests/test_battery_guardrail_refusal.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import types
from datetime import datetime, timezone

_COMPONENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_NOW = datetime(2026, 11, 27, 3, 30, 0, tzinfo=timezone.utc)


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
    helpers = _mod("homeassistant.helpers")
    event = _mod("homeassistant.helpers.event")
    event.async_track_time_change = lambda *a, **k: (lambda: None)
    event.async_call_later = lambda *a, **k: (lambda: None)
    helpers.event = event
    ha.helpers = helpers
    util = _mod("homeassistant.util")
    dt = _mod("homeassistant.util.dt")
    dt.now = lambda: _NOW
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


_install_stubs()
for _pkg in ("gl", "gl.inverters", "gl.control"):
    _m = types.ModuleType(_pkg)
    _m.__path__ = []
    sys.modules[_pkg] = _m
base = _load(os.path.join(_COMPONENT, "inverters", "base.py"), "gl.inverters.base",
             package="gl.inverters")
_load(os.path.join(_COMPONENT, "dispatch_realism.py"), "gl.dispatch_realism")
bcm = _load(os.path.join(_COMPONENT, "control", "battery_controller.py"),
            "gl.control.battery_controller", package="gl.control")
ex = _load(os.path.join(_COMPONENT, "control", "executor.py"),
           "gl.control.executor", package="gl.control")
BatteryAction = base.BatteryAction


class FakeDriver:
    brand = "Fake"
    supports_battery_control = True

    def __init__(self, soc: float, writes_ok: bool = True) -> None:
        self.soc = soc
        self.writes_ok = writes_ok
        self.calls: list[str] = []

    async def get_status(self):
        return types.SimpleNamespace(soc_pct=self.soc)

    async def force_charge(self, power_w):
        self.calls.append("charge")
        return self.writes_ok

    async def force_discharge(self, power_w):
        self.calls.append("discharge")
        return self.writes_ok

    async def set_self_consumption_mode(self):
        self.calls.append("self_use")
        return self.writes_ok

    async def set_backup_reserve(self, pct):
        return True

    def is_ready(self):  # sync probe — must not fall through to the async no-op below
        return True

    def __getattr__(self, name):  # anything else the controller probes: benign no-op
        async def _noop(*a, **k):
            return True
        return _noop


class FakeHass:
    def __init__(self) -> None:
        self.notifications: list[tuple[str, dict]] = []

        async def _call(domain, service, data, blocking=False):
            self.notifications.append((service, data))
        self.services = types.SimpleNamespace(async_call=_call)

    def async_create_task(self, coro):
        coro.close()


def _make(soc: float, writes_ok: bool = True):
    hass = FakeHass()
    driver = FakeDriver(soc, writes_ok)
    cfg = bcm.GuardrailConfig(push_hardware_floor=False)
    bc = bcm.BatteryController(hass, driver, cfg)
    exe = ex.ScheduleExecutor(hass, bc)
    return hass, driver, bc, exe


def _created(hass) -> int:
    return sum(1 for s, _ in hass.notifications if s == "create")


async def _run() -> None:
    # 1. Forced charge on a full battery: refused every tick, never alerts.
    hass, driver, bc, exe = _make(soc=100.0)
    exe.set_forced_override((BatteryAction.CHARGE, 10000.0))
    for _ in range(5):
        await exe._tick()
    st = exe._status
    assert st.consecutive_apply_failures == 0, st.consecutive_apply_failures
    assert st.note == "forced_refused_charge", st.note
    assert _created(hass) == 0, hass.notifications
    assert bc.last_call_refused is True
    assert "charge" not in driver.calls and "self_use" in driver.calls, driver.calls
    print("ok  forced charge at 100% SOC -> refused, no alert")

    # 2. Planned discharge at the floor: same treatment on the plan path.
    hass, driver, bc, exe = _make(soc=bcm.GuardrailConfig().min_soc_pct)
    exe.set_plan([ex.DispatchInterval(start=_NOW, action=BatteryAction.DISCHARGE,
                                      power_w=5000.0, export_w=5000.0)], updated_at=_NOW)
    for _ in range(3):
        await exe._tick()
    assert exe._status.consecutive_apply_failures == 0
    assert exe._status.note == "refused_discharge", exe._status.note
    assert _created(hass) == 0
    print("ok  planned discharge at SOC floor -> refused, no alert")

    # 3. Genuine hardware write failure still alerts after the threshold.
    hass, driver, bc, exe = _make(soc=50.0, writes_ok=False)
    exe.set_forced_override((BatteryAction.CHARGE, 10000.0))
    for _ in range(ex._APPLY_FAILURE_NOTIFY_THRESHOLD):
        await exe._tick()
    assert exe._status.consecutive_apply_failures == ex._APPLY_FAILURE_NOTIFY_THRESHOLD
    assert exe._status.note == "forced_apply_failed_charge", exe._status.note
    assert _created(hass) == 1, hass.notifications
    assert bc.last_call_refused is False
    print("ok  real write failure -> counted and alerted")

    # 4. A refusal neither bumps nor clears an in-progress failure streak.
    hass, driver, bc, exe = _make(soc=50.0, writes_ok=False)
    exe.set_forced_override((BatteryAction.CHARGE, 10000.0))
    await exe._tick()
    assert exe._status.consecutive_apply_failures == 1
    driver.soc = 100.0
    await exe._tick()
    assert exe._status.consecutive_apply_failures == 1
    print("ok  refusal leaves failure streak untouched")


if __name__ == "__main__":
    asyncio.run(_run())
    print("all passed")
