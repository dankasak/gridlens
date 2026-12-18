"""Store-backed long-term minimum SOC per SOC-tracked deferrable device (soc_min.py).

One instance per config entry, shared via hass.data[DOMAIN][f"{entry_id}_soc_min"]
between the writers (number.py's GridLensMinSocPercentNumber / GridLensMinSocValueNumber)
and the reader (AdvisoryCoordinator._deferrable_for_horizon). Preloaded at setup so the
sync ``cached_*`` reads work for entity state.
"""
from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .reoptimize import request_reoptimize
from . import soc_min as sm

STORE_VERSION = 1


def update_signal(entry_id: str) -> str:
    """Fired with the affected sensor_id whenever a device's minimum changes, so the
    entities stay in sync whichever path wrote (see charge_target_store.update_signal)."""
    return f"{DOMAIN}_soc_min_updated_{entry_id}"


class SocMinStore:
    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._store = Store(hass, STORE_VERSION, f"{DOMAIN}_soc_min_{entry_id}")
        self._data: dict = {}
        self._loaded = False

    async def async_load(self) -> None:
        if not self._loaded:
            self._data = await self._store.async_load() or {}
            self._loaded = True

    def cached_percent(self, sensor_id: str) -> float:
        return sm.read_percent(self._data, sensor_id)

    def cached_value(self, sensor_id: str) -> float:
        return sm.read_value(self._data, sensor_id)

    async def async_set(self, sensor_id: str, *, percent: float | None = None,
                        value: float | None = None) -> None:
        """Raises ValueError on an out-of-range field (nothing persisted)."""
        await self.async_load()
        self._data = sm.write(self._data, sensor_id, percent=percent, value=value)
        await self._store.async_save(self._data)
        async_dispatcher_send(self._hass, update_signal(self._entry_id), sensor_id)
        request_reoptimize(self._hass, self._entry_id)
