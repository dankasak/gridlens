"""Store-backed run mode ("Optimise within schedule" / "Always run in schedule") and
daily run-hours target per deferrable load — see run_mode.py for the semantics.

One instance per config entry, shared via hass.data[DOMAIN][f"{entry_id}_run_modes"]
between the writers (select.py's GridLensRunModeSelect, number.py's
GridLensDailyRunHoursNumber) and the readers (AdvisoryCoordinator, plan_calculator,
LoadControlManager, sensor.py's deferrable_loads attribute). Preloaded at setup so the
sync ``cached_*`` reads work for the sensor attribute and the control tick.
"""
from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .reoptimize import request_reoptimize
from . import run_mode as rm

STORE_VERSION = 1


def update_signal(entry_id: str) -> str:
    """Fired with the affected sensor_id whenever a device's mode/hours change, so both
    entities stay in sync whichever path wrote (see charge_target_store.update_signal)."""
    return f"{DOMAIN}_run_mode_updated_{entry_id}"


class RunModeStore:
    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._store = Store(hass, STORE_VERSION, f"{DOMAIN}_run_modes_{entry_id}")
        self._data: dict = {}
        self._loaded = False

    async def async_load(self) -> None:
        if not self._loaded:
            self._data = await self._store.async_load() or {}
            self._loaded = True

    def cached_mode(self, sensor_id: str) -> str:
        return rm.read_mode(self._data, sensor_id)

    def cached_hours(self, sensor_id: str) -> float:
        return rm.read_hours(self._data, sensor_id)

    async def async_get_mode(self, sensor_id: str) -> str:
        await self.async_load()
        return self.cached_mode(sensor_id)

    async def async_get_hours(self, sensor_id: str) -> float:
        await self.async_load()
        return self.cached_hours(sensor_id)

    async def async_set(self, sensor_id: str, *, mode: str | None = None,
                        hours: float | None = None) -> None:
        """Raises ValueError on an invalid mode/hours (nothing persisted)."""
        await self.async_load()
        self._data = rm.write(self._data, sensor_id, mode=mode, hours=hours)
        await self._store.async_save(self._data)
        async_dispatcher_send(self._hass, update_signal(self._entry_id), sensor_id)
        request_reoptimize(self._hass, self._entry_id)
