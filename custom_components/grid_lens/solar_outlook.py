"""Multi-day solar production outlook, adjusted by Grid Lens's own shade correction.

Powers the Power Flow card's solar popup (tap the Solar node): one row per day for the
next ``OUTLOOK_DAYS`` days, adjusted kWh with the raw forecast and the p10–p90 band beside
it, plus a 30-minute curve. Added 2026-12-18.

"Adjusted" means exactly what the optimiser plans against (advisory/forecast.py's
``build()``): the provider's per-period ``pv_estimate`` × the learned hour-of-day factor
from shade_correction.py. Computed here, once, so the card never re-derives it. With shade
correction off (or not yet learned) the factors are all 1.0 and ``shade_applied`` is false —
the outlook still works, it's just the provider's own numbers.

Forecast rows are discovered by SHAPE, not entity id: any entity carrying a
``detailedForecast`` list of ``{period_start, pv_estimate[, pv_estimate10, pv_estimate90]}``
rows (Solcast's convention — its today/tomorrow/day_3…day_7 sensors all match, and so would
another provider using the same shape). Rows from every matching entity are merged by
``period_start``, so it doesn't matter how a provider splits days across entities.

The pure part (``build_outlook``) has no HA imports, so it is tested offline in
tests/test_solar_outlook.py.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, tzinfo
from typing import Any, Iterable, Optional, Sequence

_LOGGER = logging.getLogger(__name__)

OUTLOOK_DAYS = 5
FORECAST_ATTR = "detailedForecast"
REFRESH_MINUTES = 15
# While no forecast entity has been found yet — the normal state for the first seconds after
# a restart, when this sensor is set up before the forecast integration has published —
# rescan this often instead of waiting a full REFRESH_MINUTES. Found live 2026-12-18: the
# sensor sat `unavailable` (so the card couldn't find it) after its first restart.
STARTUP_RETRY_SECONDS = 60


def _parse(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _num(value: Any) -> Optional[float]:
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


def build_outlook(
    rows: Iterable[dict],
    factors: Optional[Sequence[float]],
    today: date,
    tz: tzinfo,
    days: int = OUTLOOK_DAYS,
) -> list[dict]:
    """One dict per local day from ``today``: kWh adjusted/raw, p10/p90 (adjusted), the
    adjusted 30-min curve in kW, and how many periods the provider actually covered.

    Period length is inferred from the rows themselves (smallest positive gap between
    consecutive starts — 30 min for Solcast), not assumed. A day with no rows at all is
    still returned, with ``periods: 0``, so the card can say "no forecast" rather than
    silently showing fewer days."""
    merged: dict[datetime, dict] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        start = _parse(row.get("period_start"))
        if start is None or start.tzinfo is None:
            continue
        merged[start] = row
    starts = sorted(merged)
    gaps = [
        (b - a).total_seconds() for a, b in zip(starts, starts[1:]) if b > a
    ]
    period_h = (min(gaps) / 3600.0) if gaps else 0.5
    # A provider gap (missing hours) must not be mistaken for a 3-hour period.
    period_h = min(period_h, 1.0)
    curve_slots = max(1, int(round(24 / period_h)))

    f = list(factors) if factors and len(factors) == 24 else None
    out = []
    for d in range(days):
        day = today + timedelta(days=d)
        out.append({
            "date": day.isoformat(),
            "kwh": 0.0, "raw_kwh": 0.0, "p10_kwh": None, "p90_kwh": None,
            "periods": 0, "peak_kw": 0.0,
            "curve_kw": [0.0] * curve_slots,
        })
    by_date = {o["date"]: o for o in out}
    has_p10 = any("pv_estimate10" in merged[s] for s in starts)
    has_p90 = any("pv_estimate90" in merged[s] for s in starts)
    for o in out:
        if has_p10:
            o["p10_kwh"] = 0.0
        if has_p90:
            o["p90_kwh"] = 0.0

    for start in starts:
        local = start.astimezone(tz)
        o = by_date.get(local.date().isoformat())
        if o is None:
            continue
        row = merged[start]
        kw = _num(row.get("pv_estimate"))
        if kw is None:
            continue
        factor = f[local.hour] if f is not None else 1.0
        adj = kw * factor
        o["kwh"] += adj * period_h
        o["raw_kwh"] += kw * period_h
        if o["p10_kwh"] is not None:
            o["p10_kwh"] += (_num(row.get("pv_estimate10")) or 0.0) * factor * period_h
        if o["p90_kwh"] is not None:
            o["p90_kwh"] += (_num(row.get("pv_estimate90")) or 0.0) * factor * period_h
        o["periods"] += 1
        o["peak_kw"] = max(o["peak_kw"], adj)
        idx = int((local.hour * 60 + local.minute) / (period_h * 60))
        if 0 <= idx < curve_slots:
            o["curve_kw"][idx] = round(adj, 3)

    for o in out:
        for k in ("kwh", "raw_kwh", "p10_kwh", "p90_kwh", "peak_kw"):
            if o[k] is not None:
                o[k] = round(o[k], 2)
    return out


def collect_forecast_rows(states: Iterable[Any]) -> tuple[list[dict], list[str]]:
    """Every ``detailedForecast`` row on any entity, plus the entity ids they came from."""
    rows: list[dict] = []
    sources: list[str] = []
    for st in states:
        attr = (st.attributes or {}).get(FORECAST_ATTR)
        if not isinstance(attr, list) or not attr:
            continue
        first = attr[0]
        if not isinstance(first, dict) or "period_start" not in first or "pv_estimate" not in first:
            continue
        rows.extend(attr)
        sources.append(st.entity_id)
    return rows, sorted(sources)


# ------------------------------------------------------------------------------ HA entity
try:  # pragma: no cover - the offline tests import only the pure functions above
    from homeassistant.components.sensor import SensorEntity, SensorStateClass
    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
    from homeassistant.core import callback
    from homeassistant.helpers.event import async_call_later, async_track_time_interval
    from homeassistant.util import dt as dt_util

    from .const import DOMAIN

    class SolarOutlookSensor(SensorEntity):
        """State = adjusted kWh forecast for the rest of today + the next 4 days combined.

        ``days`` (the per-day table, including 48-slot curves) is excluded from the
        recorder: it changes every refresh and is only ever read live by the card."""

        _attr_has_entity_name = False
        _attr_icon = "mdi:solar-power-variant"
        _attr_native_unit_of_measurement = "kWh"
        _attr_state_class = None
        _unrecorded_attributes = frozenset({"days"})

        def __init__(self, hass, entry) -> None:
            self.hass = hass
            self._entry = entry
            self._attr_name = "Solar Outlook"
            self._attr_unique_id = f"{entry.entry_id}_solar_outlook"
            self._days: list[dict] = []
            self._sources: list[str] = []
            self._shade_applied = False
            self._unsub = None
            self._unsub_retry = None

        @property
        def device_info(self):
            return {
                "identifiers": {(DOMAIN, self._entry.entry_id)},
                "name": "Grid Lens",
                "manufacturer": "Custom Integration",
                "model": "Plan Analyzer",
            }

        async def async_added_to_hass(self) -> None:
            self._refresh()
            # Every handler is a @callback: a plain function/lambda is run by HA in a worker
            # thread, where async_write_ha_state() raises.
            self._unsub = async_track_time_interval(
                self.hass, self._on_timer, timedelta(minutes=REFRESH_MINUTES)
            )
            if not self.hass.is_running:
                self.async_on_remove(self.hass.bus.async_listen_once(
                    EVENT_HOMEASSISTANT_STARTED, self._on_timer
                ))

        async def async_will_remove_from_hass(self) -> None:
            if self._unsub is not None:
                self._unsub()
                self._unsub = None
            if self._unsub_retry is not None:
                self._unsub_retry()
                self._unsub_retry = None

        @callback
        def _on_timer(self, _arg=None) -> None:
            self._refresh()

        @callback
        def _on_retry(self, _now=None) -> None:
            self._unsub_retry = None
            self._refresh()

        def _schedule_retry(self) -> None:
            if self._unsub_retry is None:
                self._unsub_retry = async_call_later(
                    self.hass, STARTUP_RETRY_SECONDS, self._on_retry
                )

        def _factors(self) -> Optional[list[float]]:
            shade = self.hass.data.get(DOMAIN, {}).get(
                f"{self._entry.entry_id}_shade_correction"
            )
            if shade is None:
                return None
            try:
                return shade.factors
            except Exception:  # noqa: BLE001 — a display sensor must never take setup down
                return None

        def _refresh(self) -> None:
            rows, sources = collect_forecast_rows(self.hass.states.async_all("sensor"))
            factors = self._factors()
            now = dt_util.now()
            self._days = build_outlook(rows, factors, now.date(), now.tzinfo)
            self._sources = sources
            self._shade_applied = factors is not None and any(
                abs(x - 1.0) > 1e-6 for x in factors
            )
            if not sources:
                self._schedule_retry()
            self.async_write_ha_state()

        @property
        def available(self) -> bool:
            return bool(self._sources)

        @property
        def native_value(self) -> Optional[float]:
            if not self._days:
                return None
            return round(sum(d["kwh"] for d in self._days), 2)

        @property
        def extra_state_attributes(self) -> dict[str, Any]:
            return {
                # Presence of `solar_outlook: true` is how the card finds this entity.
                "solar_outlook": True,
                "days": self._days,
                "shade_applied": self._shade_applied,
                "forecast_entities": self._sources,
            }
except ImportError:  # offline test environment
    pass
