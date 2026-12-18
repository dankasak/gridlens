"""Offline tests for the timed deferrable-load override (select.py, 2026-12-18).

`grid_lens.set_load_override` with `duration_minutes` = "Force On for 2 h, then Auto". The
properties that matter are the safety ones: the expiry really fires and hands back to
Auto, a later request cancels an earlier timer, a plain select_option is indefinite, and
an expiry that passed while HA was down restores as Auto rather than leaving an EV forced
on indefinitely.

HA is stubbed (same pattern as test_load_override.py). Run: python3 tests/test_timed_override.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import types
from datetime import datetime, timedelta, timezone

_COMPONENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_T0 = datetime(2026, 12, 18, 0, 0, 0, tzinfo=timezone.utc)
_NOW = [_T0]
_TIMERS: list = []   # [when, action, cancelled-flag-list]


def _install_stubs() -> None:
    def _mod(name):
        m = types.ModuleType(name)
        sys.modules[name] = m
        return m

    ha = _mod("homeassistant")
    core = _mod("homeassistant.core")
    core.HomeAssistant = type("HomeAssistant", (), {})
    core.ServiceCall = type("ServiceCall", (), {})
    core.callback = lambda fn: fn
    exc = _mod("homeassistant.exceptions")

    class ServiceValidationError(Exception):
        pass
    exc.ServiceValidationError = ServiceValidationError

    _mod("homeassistant.components")
    sel = _mod("homeassistant.components.select")

    class SelectEntity:
        hass = None
        entity_id = "select.x"

        @property
        def current_option(self):
            return self._attr_current_option

        def async_write_ha_state(self):
            self.writes = getattr(self, "writes", 0) + 1
    sel.SelectEntity = SelectEntity

    ce = _mod("homeassistant.config_entries")
    ce.ConfigEntry = type("ConfigEntry", (), {})
    _mod("homeassistant.helpers")
    disp = _mod("homeassistant.helpers.dispatcher")
    disp.async_dispatcher_connect = lambda *a, **k: (lambda: None)
    ep = _mod("homeassistant.helpers.entity_platform")
    ep.AddEntitiesCallback = object
    ev = _mod("homeassistant.helpers.event")

    def track(hass, action, when):
        rec = [when, action, [False]]
        _TIMERS.append(rec)
        return lambda: rec[2].__setitem__(0, True)
    ev.async_track_point_in_utc_time = track

    rs = _mod("homeassistant.helpers.restore_state")

    class RestoreEntity:
        _last = None

        async def async_added_to_hass(self):
            pass

        async def async_will_remove_from_hass(self):
            pass

        async def async_get_last_state(self):
            return self._last
    rs.RestoreEntity = RestoreEntity

    util = _mod("homeassistant.util")
    dt = _mod("homeassistant.util.dt")
    dt.utcnow = lambda: _NOW[0]
    dt.parse_datetime = lambda s: datetime.fromisoformat(s) if s else None
    util.dt = dt

    vol = _mod("voluptuous")
    vol.Required = vol.Optional = lambda k: k
    vol.In = vol.All = vol.Coerce = vol.Range = lambda *a, **k: None

    for pkg in ("gl",):
        m = types.ModuleType(pkg)
        m.__path__ = []
        sys.modules[pkg] = m
    _load(os.path.join(_COMPONENT, "const.py"), "gl.const", package="gl")
    _load(os.path.join(_COMPONENT, "charge_timing_preference.py"),
          "gl.charge_timing_preference", package="gl")
    _load(os.path.join(_COMPONENT, "run_mode.py"), "gl.run_mode", package="gl")
    el = types.ModuleType("gl.entity_lookup")
    el.async_get_energy_dashboard_names = None
    el.resolve_device_name = None
    sys.modules["gl.entity_lookup"] = el


def _load(path, fqname, package=None):
    spec = importlib.util.spec_from_file_location(fqname, path)
    module = importlib.util.module_from_spec(spec)
    if package is not None:
        module.__package__ = package
    sys.modules[fqname] = module
    spec.loader.exec_module(module)
    return module


_install_stubs()
S = _load(os.path.join(_COMPONENT, "select.py"), "gl.select", package="gl")


class FakeManager:
    def __init__(self):
        self.calls = []
        self.mode = None

    async def set_override(self, index, mode, *, actuate=True):
        self.calls.append((mode, actuate))
        self.mode = mode
        return True

    def get_override(self, index):
        return self.mode


class FakeState:
    def __init__(self, state, attrs):
        self.state, self.attributes = state, attrs


def _entity(last=None):
    ctrl = types.SimpleNamespace(name="EV", sensor_id="sensor.ev", join_key="number.ev")
    entry = types.SimpleNamespace(entry_id="e1")
    mgr = FakeManager()
    e = S.GridLensLoadOverrideSelect(mgr, entry, 0, ctrl)
    e.hass = object()
    e._last = last
    return e, mgr


def _live_timers():
    return [t for t in _TIMERS if not t[2][0]]


async def _fire_due():
    for t in list(_live_timers()):
        if t[0] <= _NOW[0]:
            t[2][0] = True
            await t[1](_NOW[0])


async def t_timed_force_on_reverts_to_auto():
    _TIMERS.clear(); _NOW[0] = _T0
    e, mgr = _entity()
    await e.async_set_override("Force On", 120)
    assert e.current_option == "Force On"
    assert e.extra_state_attributes["override_until"] == (_T0 + timedelta(hours=2)).isoformat()
    _NOW[0] = _T0 + timedelta(minutes=119)
    await _fire_due()
    assert e.current_option == "Force On"
    _NOW[0] = _T0 + timedelta(hours=2)
    await _fire_due()
    assert e.current_option == "Auto"
    assert mgr.calls[-1] == (None, True)
    assert e.extra_state_attributes["override_until"] is None


async def t_plain_select_is_indefinite_and_cancels_timer():
    _TIMERS.clear(); _NOW[0] = _T0
    e, mgr = _entity()
    await e.async_set_override("Force On", 60)
    await e.async_select_option("Force Off")
    assert _live_timers() == []
    _NOW[0] = _T0 + timedelta(hours=5)
    await _fire_due()
    assert e.current_option == "Force Off"


async def t_later_request_replaces_timer():
    _TIMERS.clear(); _NOW[0] = _T0
    e, _ = _entity()
    await e.async_set_override("Force On", 30)
    await e.async_set_override("Force On", 240)
    assert len(_live_timers()) == 1
    _NOW[0] = _T0 + timedelta(minutes=31)
    await _fire_due()
    assert e.current_option == "Force On"


async def t_auto_ignores_duration():
    _TIMERS.clear(); _NOW[0] = _T0
    e, _ = _entity()
    await e.async_set_override("Auto", 60)
    assert _live_timers() == [] and e.extra_state_attributes["override_until"] is None


async def t_restore_unexpired_rearms_without_actuating():
    _TIMERS.clear(); _NOW[0] = _T0
    until = (_T0 + timedelta(hours=1)).isoformat()
    e, mgr = _entity(FakeState("Force On", {"override_until": until}))
    await e.async_added_to_hass()
    assert e.current_option == "Force On"
    assert mgr.calls == [("on", False)]
    assert len(_live_timers()) == 1


async def t_restore_expired_comes_back_auto():
    _TIMERS.clear(); _NOW[0] = _T0
    until = (_T0 - timedelta(minutes=5)).isoformat()
    e, mgr = _entity(FakeState("Force On", {"override_until": until}))
    await e.async_added_to_hass()
    assert e.current_option == "Auto"
    assert mgr.calls == []            # never re-armed Force On
    assert _live_timers() == []


async def t_restore_untimed_force_unchanged():
    _TIMERS.clear(); _NOW[0] = _T0
    e, mgr = _entity(FakeState("Force Off", {"override_until": None}))
    await e.async_added_to_hass()
    assert e.current_option == "Force Off" and mgr.calls == [("off", False)]
    assert _live_timers() == []


async def t_service_rejects_other_selects():
    class Other:
        entity_id = "select.other"
    call = types.SimpleNamespace(data={"option": "Force On"})
    try:
        await S._handle_set_load_override(Other(), call)
    except Exception as err:  # noqa: BLE001
        assert "not a Grid Lens" in str(err)
    else:
        raise AssertionError("accepted a non-override select")


def main():
    tests = [(n, f) for n, f in globals().items() if n.startswith("t_")]
    ok = 0
    for name, fn in tests:
        try:
            asyncio.run(fn())
            print(f"ok   {name}")
            ok += 1
        except Exception as err:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}: {err!r}")
    print(f"\n{ok}/{len(tests)} passed")
    sys.exit(0 if ok == len(tests) else 1)


if __name__ == "__main__":
    main()
