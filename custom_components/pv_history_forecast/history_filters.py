"""Plausibility filters and snow detection for the daily PV history.

The daily summary from the SQL query feeds the forecast templates (comparison
pool) and the retune. Days that say nothing about the weather/yield relation
are removed:

* implausible yields, e.g. a broken lifetime-energy counter that adds
  thousands of kWh to a single day;
* blocked days: snow on the panels (or an outage).

Snow is detected in two ways:

* With several PV sensors the sensors are compared with each other. Snow
  usually covers one roof side while a facade/balcony or the other side keeps
  producing; this comparison does not depend on the weather (fog darkens all
  sensors alike).
* With a single sensor the day's yield is compared with what days with
  comparable weather produced, and only cold days count.

The resulting snow state (share of the plant that is covered) is carried from
day to day while it stays cold and is handed to the templates as factors for
the rest of today and for tomorrow.

Pure Python without Home Assistant imports, so it can be tested on its own.
"""
from __future__ import annotations

import json
import math
import statistics
from datetime import datetime
from typing import Any, Mapping

# Single sensor: a day counts as snow-covered if its average daytime temperature is
# at most SNOW_MAX_TEMP, comparable days produced at least SNOW_MIN_EXPECTED kWh and
# the actual yield stayed below SNOW_MAX_RATIO of that.
SNOW_MAX_TEMP = 5.0
SNOW_MAX_RATIO = 0.2
SNOW_MIN_EXPECTED = 1.0

# Several sensors: a sensor is blocked when its yield relative to its usual share
# is below BLOCK_RELATIVE of the best sensor's; the best sensor must have produced
# at least BLOCK_MIN_REFERENCE kWh, otherwise there is too little light to judge.
# (Measured Nov/Dec 2026: snow-covered strings 0.00-0.04, free strings >= 0.25 even
# on sunny winter days when a vertical facade module outperforms the roof.)
BLOCK_RELATIVE = 0.1
BLOCK_MIN_REFERENCE = 0.3
BLOCK_MIN_SHARE = 0.05
# A day is left out of the comparison days when at least this share was blocked.
BLOCKED_DAY_SHARE = 0.2
# ... unless enough of the plant was still producing: then the day is kept with its
# yield scaled up to the whole plant, so its weather stays in the comparison days.
REPAIR_MIN_FACTOR = 0.5
SHARE_WINDOW_DAYS = 90

# Today counts as snow-covered for the tomorrow forecast when the production-so-far
# factor of the remaining-today forecast is at most this value (single sensor).
SNOW_COVER_MAX_FACTOR = 0.3


def normalize_daily_summary(raw: Any) -> list[dict[str, Any]]:
    """Return the daily summary as a list of dicts (SQL may deliver JSON text)."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    days: list[dict[str, Any]] = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, str):
            try:
                item = json.loads(item)
            except ValueError:
                continue
        if isinstance(item, dict):
            days.append(item)
    return days


def _metric(day: Mapping[str, Any], block: str, key: str, default: float) -> float:
    try:
        value = (day.get(block) or {}).get(key)
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _float_or_none(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def implausible_yield_cap(yields: list[float], pv_max: float = 0.0) -> float | None:
    """Return the daily yield above which a day is implausible, None with too little data.

    Deliberately generous robust fence: median + max(12 robust sigma, 4 x median).
    A configured pv_max only tightens it down to 1.5 x pv_max, never below
    3 x median (protects against a stale or accidentally low setting).
    """
    values = [y for y in yields if y > 0.1]
    if len(values) < 20:
        return None
    median_yield = float(statistics.median(values))
    mad = float(statistics.median(abs(v - median_yield) for v in values))
    cap = median_yield + max(12.0 * 1.4826 * mad, 4.0 * median_yield)
    if pv_max > 0:
        cap = min(cap, max(float(pv_max) * 1.5, median_yield * 3.0))
    return cap


def _day_length(doy: int, latitude: float) -> float:
    return 12.0 + 4.0 * (latitude / 50.0) * math.cos((doy - 172) * 2 * math.pi / 365)


def expected_total_yield(
    target: Mapping[str, Any],
    others: list[Mapping[str, Any]],
    params: Mapping[str, Any],
    latitude: float,
    pv_max: float = 0.0,
) -> float | None:
    """Weighted top-N yield of the most similar days (same logic as the tomorrow forecast)."""
    try:
        t_dt = datetime.strptime(str(target["day"]), "%Y-%m-%d")
    except (KeyError, ValueError):
        return None
    top_n = int(params.get("top_n", 10))
    uv_weight = float(params.get("uv_weight", 1.0))
    temp_weight = float(params.get("temp_weight", 0.08))
    precip_weight = float(params.get("precip_weight", 0.03))
    temp_coeff = float(params.get("temp_coeff", -0.003))
    recency_amp = float(params.get("recency_amp", 0.30))
    season_exponent = float(params.get("season_exponent", 1.0))
    doy_weight = float(params.get("doy_weight", 0.05))

    t_cloud = _metric(target, "total", "cloud", 50.0)
    t_uv = _metric(target, "total", "uv", 0.0)
    t_temp = _metric(target, "total", "temp", 15.0)
    t_precip = _metric(target, "total", "precip", 0.0)
    t_doy = int(t_dt.strftime("%j"))
    dl_t = _day_length(t_doy, latitude)

    pool: list[tuple[float, float]] = []
    for day in others:
        y_total = _metric(day, "total", "pv_yield", 0.0)
        if y_total <= 0.05:
            continue
        try:
            d_dt = datetime.strptime(str(day["day"]), "%Y-%m-%d")
        except (KeyError, ValueError):
            continue
        doy = int(d_dt.strftime("%j"))
        dl_i = _day_length(doy, latitude)
        s_korr = min((dl_t / dl_i) ** season_exponent, 1.35) if dl_i > 0 else 1.0
        temp_h = _metric(day, "total", "temp", 15.0)
        tf = min(max(1.0 + (t_temp - temp_h) * temp_coeff, 0.85), 1.15)
        y = y_total * s_korr * tf
        if pv_max > 0:
            y = min(y, pv_max)
        cloud_h = _metric(day, "total", "cloud", 0.0)
        diff_c = abs(cloud_h - t_cloud)
        if t_uv > 0:
            uv_w = min(0.3 + 0.4 * (t_cloud / 100.0), 0.7)
            diff = diff_c * (1.0 - uv_w) + abs(_metric(day, "total", "uv", 0.0) - t_uv) * 6.0 * uv_w * uv_weight
        else:
            diff = diff_c
        diff += abs(t_temp - temp_h) * temp_weight
        diff += abs(_metric(day, "total", "precip", 0.0) - t_precip) * precip_weight
        doy_diff = abs(t_doy - doy)
        doy_diff = 365.0 - doy_diff if doy_diff > 182.5 else doy_diff
        diff += doy_diff * doy_weight
        days_apart = abs((t_dt - d_dt).days)
        w = (1.0 / max(diff * 0.5, 0.1)) * (1.0 + recency_amp * max(1.0 - days_apart / 30.0, 0.0))
        pool.append((w, y))
    if not pool:
        return None
    pool.sort(key=lambda item: item[0], reverse=True)
    top = pool[:top_n]
    total_w = sum(w for w, _ in top)
    return sum(w * y for w, y in top) / total_w if total_w > 0 else None


# --- several PV sensors -------------------------------------------------------

def _sensor_yields(raw: Any) -> dict[str, float] | None:
    """Per-sensor yields {sensor key: kWh}; None if missing or fewer than two sensors."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(raw, dict):
        return None
    yields = {str(k): v for k, v in ((k, _float_or_none(v)) for k, v in raw.items()) if v is not None}
    return yields if len(yields) >= 2 else None


def blocked_sensors(
    yields: Mapping[str, float] | None, shares: Mapping[str, float] | None
) -> tuple[float, list[str]] | None:
    """Return (blocked share of the plant, blocked sensor keys), None if it cannot be judged."""
    if not yields or not shares:
        return None
    relevant = {k: s for k, s in shares.items() if s >= BLOCK_MIN_SHARE and k in yields}
    if len(relevant) < 2:
        return None
    normalized = {k: max(yields[k], 0.0) / s for k, s in relevant.items()}
    best = max(normalized, key=normalized.get)
    if yields[best] < BLOCK_MIN_REFERENCE:
        return None
    blocked = sorted(k for k, n in normalized.items() if n < BLOCK_RELATIVE * normalized[best])
    return round(sum(relevant[k] for k in blocked), 4), blocked


def sensor_shares(days: list[Mapping[str, Any]]) -> dict[str, float] | None:
    """Usual share of each PV sensor in the daily total.

    Median over the last SHARE_WINDOW_DAYS days with at least 1 kWh; a second pass
    leaves out days on which a sensor was blocked, so a long snow period does not
    shift the shares.
    """
    recent = []
    for day in days[-SHARE_WINDOW_DAYS:]:
        yields = _sensor_yields(day.get("pv_sensors"))
        total = sum(yields.values()) if yields else 0.0
        if yields and total >= 1.0:
            recent.append((yields, total))
    if len(recent) < 10:
        return None

    def median_shares(rows: list[tuple[dict[str, float], float]]) -> dict[str, float] | None:
        keys = sorted({k for yields, _ in rows for k in yields})
        if len(keys) < 2 or len(rows) < 10:
            return None
        med = {k: statistics.median(max(yields.get(k, 0.0), 0.0) / total for yields, total in rows) for k in keys}
        norm = sum(med.values())
        return {k: v / norm for k, v in med.items()} if norm > 0 else None

    first = median_shares(recent)
    if first is None:
        return None
    clean = [(y, t) for y, t in recent if not (blocked_sensors(y, first) or (0.0, []))[1]]
    return median_shares(clean) or first


# --- cleaning and snow state ---------------------------------------------------

def analyze_history(
    days: list[dict[str, Any]],
    *,
    params: Mapping[str, Any],
    latitude: float,
    pv_max: float = 0.0,
    today_sensors: Any = None,
    today_temp: float | None = None,
    tomorrow_temp: float | None = None,
) -> dict[str, Any]:
    """Clean the history and derive the snow state.

    Returns a dict with
      kept        days for templates and retune,
      outliers    [(day, yield)] with implausible yields,
      blocked     {day: share of normal production} for left-out days,
      blocked_by  {day: "sensors" | "plant"},
      snow_state  {"factor_today", "factor_tomorrow", "blocked_share", "basis", "since", "sensors"}.
    """
    cap = implausible_yield_cap([_metric(d, "total", "pv_yield", 0.0) for d in days], pv_max)
    outliers: list[tuple[str, float]] = []
    plausible: list[dict[str, Any]] = []
    for day in days:
        y = _metric(day, "total", "pv_yield", 0.0)
        if cap is not None and y > cap:
            outliers.append((str(day.get("day")), y))
        else:
            plausible.append(day)

    shares = sensor_shares(plausible)
    blocked: dict[str, float] = {}
    blocked_by: dict[str, str] = {}
    # snow carried from day to day: (blocked share, since, sensors)
    carried: tuple[float, str | None, list[str]] = (0.0, None, [])

    for idx, day in enumerate(plausible):
        key = str(day.get("day"))
        temp = _metric(day, "total", "temp", 15.0)
        per_sensor = blocked_sensors(_sensor_yields(day.get("pv_sensors")), shares)
        share_blocked: float | None = None
        sensors: list[str] = []
        if per_sensor is not None:
            share_blocked, sensors = per_sensor
            if share_blocked >= BLOCKED_DAY_SHARE:
                blocked[key] = round(1.0 - share_blocked, 4)
                blocked_by[key] = "sensors"
        elif temp <= SNOW_MAX_TEMP:
            others = plausible[:idx] + plausible[idx + 1:]
            expected = expected_total_yield(day, others, params, latitude, pv_max)
            if expected is not None and expected >= SNOW_MIN_EXPECTED:
                ratio = _metric(day, "total", "pv_yield", 0.0) / expected
                share_blocked = 0.0
                if ratio < SNOW_MAX_RATIO:
                    blocked[key] = round(ratio, 4)
                    blocked_by[key] = "plant"
                    share_blocked = 1.0 - ratio
        # carry the snow state: a judged day sets it, an unjudged cold day keeps it,
        # a warm day ends it
        if share_blocked is not None:
            if share_blocked >= BLOCKED_DAY_SHARE:
                since = carried[1] if carried[0] >= BLOCKED_DAY_SHARE else key
                carried = (share_blocked, since, sensors)
            else:
                carried = (0.0, None, [])
        elif temp > SNOW_MAX_TEMP:
            carried = (0.0, None, [])

    # today: per-sensor evidence so far overrides what was carried over night
    basis = "history"
    today_judged = blocked_sensors(_sensor_yields(today_sensors), shares)
    if today_judged is not None:
        share_today, sensors_today = today_judged
        if share_today >= BLOCKED_DAY_SHARE:
            carried = (share_today, carried[1] if carried[0] >= BLOCKED_DAY_SHARE else "today", sensors_today)
        else:
            carried = (0.0, None, [])
        basis = "today"
    elif carried[0] > 0 and today_temp is not None and today_temp > SNOW_MAX_TEMP:
        carried = (0.0, None, [])

    share_now = carried[0] if carried[0] >= BLOCKED_DAY_SHARE else 0.0
    factor_now = round(max(1.0 - share_now, 0.03), 4)
    persists = tomorrow_temp is None or tomorrow_temp <= SNOW_MAX_TEMP
    snow_state = {
        "blocked_share": round(share_now, 4),
        "factor_today": factor_now,
        "factor_tomorrow": factor_now if persists else 1.0,
        "basis": basis if share_now > 0 else None,
        "since": carried[1] if share_now > 0 else None,
        "sensors": carried[2] if share_now > 0 else [],
        "per_sensor": shares is not None,
    }
    kept: list[dict[str, Any]] = []
    repaired: dict[str, float] = {}
    for day in plausible:
        key = str(day.get("day"))
        factor = blocked.get(key)
        if factor is None:
            kept.append(day)
        elif blocked_by.get(key) == "sensors" and REPAIR_MIN_FACTOR is not None and factor >= REPAIR_MIN_FACTOR:
            fixed = dict(day)
            for block in ("total", "remaining"):
                if isinstance(day.get(block), dict):
                    fixed[block] = dict(day[block], pv_yield=round(_metric(day, block, "pv_yield", 0.0) / factor, 2))
            kept.append(fixed)
            repaired[key] = factor
    return {"kept": kept, "repaired": repaired, "outliers": outliers, "blocked": blocked, "blocked_by": blocked_by,
            "snow_state": snow_state, "shares": shares}


def summarize_today_performance(rendered: Any, day: str) -> dict[str, Any] | None:
    """Turn the rendered production-so-far evaluation into the record for the tomorrow forecast.

    Returns None when there is nothing to evaluate (night, no forecast yet).
    """
    if isinstance(rendered, str):
        try:
            rendered = json.loads(rendered)
        except ValueError:
            return None
    if not isinstance(rendered, dict):
        return None
    try:
        factor = float(rendered["factor"])
        temp = float(rendered["temp"])
    except (KeyError, TypeError, ValueError):
        return None
    if not math.isfinite(factor):
        return None

    def _num(key: str) -> float | None:
        value = _float_or_none(rendered.get(key))
        return round(value, 3) if value is not None else None

    return {
        "date": day,
        "factor": round(factor, 4),
        "snow_covered": factor <= SNOW_COVER_MAX_FACTOR and temp <= SNOW_MAX_TEMP,
        "actual_so_far": _num("actual_so_far"),
        "expected_so_far": _num("expected_so_far"),
        "ratio": _num("ratio"),
        "temp": round(temp, 1),
    }
