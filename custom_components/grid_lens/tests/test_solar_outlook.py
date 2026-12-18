"""Offline tests for solar_outlook.build_outlook / collect_forecast_rows.

Run: python3 tests/test_solar_outlook.py
"""
from __future__ import annotations

import importlib.util
import os
import sys
import types
from datetime import date, datetime, timedelta, timezone

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("solar_outlook", os.path.join(_HERE, "solar_outlook.py"))
so = importlib.util.module_from_spec(spec)
spec.loader.exec_module(so)

TZ = timezone(timedelta(hours=11))   # AEDT
TODAY = date(2026, 12, 18)


def day_rows(d: date, kw: float = 4.0, p10=None, p90=None, start_h=6, end_h=20):
    rows = []
    t = datetime(d.year, d.month, d.day, 0, 0, tzinfo=TZ)
    for i in range(48):
        st = t + timedelta(minutes=30 * i)
        on = start_h <= st.hour < end_h
        r = {"period_start": st.isoformat(), "pv_estimate": kw if on else 0.0}
        if p10 is not None:
            r["pv_estimate10"] = p10 if on else 0.0
        if p90 is not None:
            r["pv_estimate90"] = p90 if on else 0.0
        rows.append(r)
    return rows


def t_raw_when_no_factors():
    rows = sum((day_rows(TODAY + timedelta(days=i)) for i in range(7)), [])
    out = so.build_outlook(rows, None, TODAY, TZ)
    assert len(out) == 5
    assert out[0]["date"] == "2026-12-18"
    assert out[0]["kwh"] == 56.0 and out[0]["raw_kwh"] == 56.0   # 14 h × 4 kW
    assert out[0]["periods"] == 48 and len(out[0]["curve_kw"]) == 48
    assert out[0]["p10_kwh"] is None


def t_factors_applied_per_local_hour():
    f = [1.0] * 24
    f[7] = 0.5        # 07:00–08:00 local halved
    out = so.build_outlook(day_rows(TODAY), f, TODAY, TZ)
    assert out[0]["raw_kwh"] == 56.0
    assert out[0]["kwh"] == 54.0                                  # lose 0.5 × 4 kW × 1 h
    assert out[0]["curve_kw"][14] == 2.0 and out[0]["curve_kw"][16] == 4.0


def t_percentiles_scaled_by_factor():
    f = [0.5] * 24
    out = so.build_outlook(day_rows(TODAY, 4, p10=2, p90=6), f, TODAY, TZ)
    assert out[0]["p10_kwh"] == 14.0 and out[0]["p90_kwh"] == 42.0


def t_utc_rows_bucket_by_local_date():
    # Same rows expressed in UTC must land on the same local days.
    rows = [dict(r, period_start=datetime.fromisoformat(r["period_start"]).astimezone(timezone.utc).isoformat())
            for r in day_rows(TODAY)]
    out = so.build_outlook(rows, None, TODAY, TZ)
    assert out[0]["kwh"] == 56.0 and out[1]["periods"] == 0


def t_missing_days_reported_not_dropped():
    out = so.build_outlook(day_rows(TODAY), None, TODAY, TZ)
    assert [o["periods"] for o in out] == [48, 0, 0, 0, 0]


def t_duplicate_rows_merge():
    rows = day_rows(TODAY) + day_rows(TODAY)
    assert so.build_outlook(rows, None, TODAY, TZ)[0]["kwh"] == 56.0


def t_collect_by_shape():
    S = lambda eid, attrs: types.SimpleNamespace(entity_id=eid, attributes=attrs)
    states = [
        S("sensor.fc_today", {"detailedForecast": day_rows(TODAY)}),
        S("sensor.other", {"detailedForecast": [{"foo": 1}]}),
        S("sensor.plain", {"unit_of_measurement": "kWh"}),
    ]
    rows, src = so.collect_forecast_rows(states)
    assert src == ["sensor.fc_today"] and len(rows) == 48


if __name__ == "__main__":
    tests = [(n, f) for n, f in globals().items() if n.startswith("t_")]
    ok = 0
    for n, f in tests:
        try:
            f(); print(f"ok   {n}"); ok += 1
        except Exception as e:  # noqa: BLE001
            import traceback; traceback.print_exc(); print(f"FAIL {n}")
    print(f"\n{ok}/{len(tests)} passed")
    sys.exit(0 if ok == len(tests) else 1)
