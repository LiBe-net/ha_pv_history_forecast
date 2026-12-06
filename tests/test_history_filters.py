import importlib.util
import json
import pathlib
import unittest
from datetime import date, timedelta

MODULE_PATH = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "pv_history_forecast" / "history_filters.py"
SPEC = importlib.util.spec_from_file_location("history_filters_test_module", MODULE_PATH)
assert SPEC and SPEC.loader
hf = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hf)

PARAMS = {"top_n": 10, "recency_amp": 0.0, "season_exponent": 1.8, "doy_weight": 0.2, "uv_weight": 0.1,
          "temp_weight": 2.0, "temp_coeff": -0.0025, "precip_weight": 2.5}
LAT = 47.9
# usual split of a plant: two roof sides and a vertical balcony module
SPLIT = {"508": 0.48, "513": 0.41, "1477": 0.11}


def make_day(d: date, cloud: float, temp: float, yield_kwh: float, precip: float = 0.0, sensors: dict | None = None) -> dict:
    weather = {"cloud": cloud, "uv": 0.5, "temp": temp, "precip": precip}
    day = {"day": d.isoformat(), "remaining": dict(weather, pv_yield=yield_kwh / 2),
           "total": dict(weather, pv_yield=yield_kwh)}
    if sensors is not None:
        day["pv_sensors"] = sensors
    return day


def history(start: date, n: int, temp: float = 8.0, split: dict | None = None) -> list[dict]:
    """Plausible autumn history: yield falls with cloud cover."""
    days = []
    for i in range(n):
        cloud = (i * 37) % 101
        y = 30.0 * (1.05 - cloud / 100.0)
        sensors = {k: round(y * s, 3) for k, s in split.items()} if split else None
        days.append(make_day(start + timedelta(days=i), cloud, temp + (i % 5), y, sensors=sensors))
    return days


def analyze(days, **kw):
    return hf.analyze_history(days, params=PARAMS, latitude=LAT, pv_max=0.0, **kw)


class NormalizeTest(unittest.TestCase):
    def test_accepts_json_text_and_json_items(self) -> None:
        item = make_day(date(2026, 11, 1), 50, 5, 10)
        self.assertEqual(hf.normalize_daily_summary(json.dumps([item])), [item])
        self.assertEqual(hf.normalize_daily_summary([json.dumps(item), item, "garbage", 3]), [item, item])
        self.assertEqual(hf.normalize_daily_summary("not json"), [])
        self.assertEqual(hf.normalize_daily_summary(None), [])


class ImplausibleCapTest(unittest.TestCase):
    def test_needs_enough_days(self) -> None:
        self.assertIsNone(hf.implausible_yield_cap([10.0] * 19))

    def test_counter_jump_is_above_cap_normal_days_below(self) -> None:
        cap = hf.implausible_yield_cap([5.0 + i for i in range(60)] + [3828.0])
        self.assertGreater(cap, 64.0)
        self.assertLess(cap, 3828.0)

    def test_pv_max_only_tightens_down_to_three_times_median(self) -> None:
        cap = hf.implausible_yield_cap([20.0] * 30 + [25.0] * 30, pv_max=5.0)
        self.assertGreaterEqual(cap, 3 * 22.5)


class SingleSensorTest(unittest.TestCase):
    def test_removes_counter_jump(self) -> None:
        days = history(date(2026, 9, 1), 60)
        days.append(make_day(date(2026, 10, 31), 20, 9, 3828.0))
        r = analyze(days)
        self.assertEqual([d for d, _ in r["outliers"]], ["2026-10-31"])
        self.assertEqual(len(r["kept"]), 60)
        self.assertEqual(r["blocked"], {})

    def test_cold_day_far_below_comparable_days_is_snow(self) -> None:
        days = history(date(2026, 9, 1), 60)
        days.append(make_day(date(2026, 11, 26), 100, 1.8, 0.4, precip=1.0))
        days.append(make_day(date(2026, 11, 27), 100, 4.5, 0.3))
        r = analyze(days, today_temp=1.0, tomorrow_temp=1.0)
        self.assertEqual(set(r["blocked"]), {"2026-11-26", "2026-11-27"})
        self.assertEqual(set(r["blocked_by"].values()), {"plant"})
        state = r["snow_state"]
        self.assertFalse(state["per_sensor"])
        self.assertLess(state["factor_today"], 0.2)
        self.assertEqual(state["since"], "2026-11-26")

    def test_warm_dark_day_is_not_snow(self) -> None:
        days = history(date(2026, 9, 1), 60)
        days.append(make_day(date(2026, 10, 31), 100, 12.0, 0.4, precip=5.0))
        self.assertEqual(analyze(days)["blocked"], {})

    def test_cold_day_in_line_with_comparable_days_is_kept(self) -> None:
        self.assertEqual(analyze(history(date(2026, 9, 1), 60, temp=1.0))["blocked"], {})


class SeveralSensorsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.days = history(date(2026, 9, 1), 80, split=SPLIT)

    def test_usual_shares(self) -> None:
        shares = hf.sensor_shares(self.days)
        for key, share in SPLIT.items():
            self.assertAlmostEqual(shares[key], share, places=2)

    def test_roof_covered_balcony_free(self) -> None:
        self.days.append(make_day(date(2026, 11, 28), 40, 1.9, 5.6, sensors={"508": 0.11, "513": 0.01, "1477": 5.5}))
        r = analyze(self.days, tomorrow_temp=1.0)
        self.assertEqual(r["blocked_by"], {"2026-11-28": "sensors"})
        self.assertAlmostEqual(r["blocked"]["2026-11-28"], 0.11, places=2)
        state = r["snow_state"]
        self.assertEqual(state["sensors"], ["508", "513"])
        self.assertAlmostEqual(state["factor_tomorrow"], 0.11, places=2)

    def test_sunny_winter_day_with_strong_balcony_is_not_snow(self) -> None:
        # measured 24.11.2026: roof sides at 0.30-0.46 of the balcony relative to their shares
        self.days.append(make_day(date(2026, 11, 24), 4, 4.2, 29.4, sensors={"508": 14.17, "513": 8.39, "1477": 6.8}))
        r = analyze(self.days)
        self.assertEqual(r["blocked"], {})
        self.assertEqual(r["snow_state"]["blocked_share"], 0.0)

    def test_state_is_carried_over_dark_cold_days_and_ends_when_warm(self) -> None:
        self.days.append(make_day(date(2026, 11, 28), 40, 1.9, 5.6, sensors={"508": 0.0, "513": 0.0, "1477": 5.5}))
        self.days.append(make_day(date(2026, 11, 29), 100, 1.0, 0.1, sensors={"508": 0.0, "513": 0.0, "1477": 0.1}))
        carried = analyze(self.days)["snow_state"]
        self.assertEqual(carried["since"], "2026-11-28")
        self.assertLess(carried["factor_today"], 0.2)
        self.days.append(make_day(date(2026, 11, 30), 100, 9.0, 0.1, sensors={"508": 0.0, "513": 0.0, "1477": 0.1}))
        self.assertEqual(analyze(self.days)["snow_state"]["blocked_share"], 0.0)

    def test_today_evidence_overrides_history(self) -> None:
        self.days.append(make_day(date(2026, 11, 30), 40, 1.9, 5.6, sensors={"508": 0.0, "513": 0.0, "1477": 5.5}))
        partly = analyze(self.days, today_sensors={"508": 1.4, "513": 0.05, "1477": 0.7})["snow_state"]
        self.assertEqual(partly["basis"], "today")
        self.assertEqual(partly["sensors"], ["513"])
        self.assertAlmostEqual(partly["factor_today"], 0.59, places=2)
        free = analyze(self.days, today_sensors={"508": 1.4, "513": 1.2, "1477": 0.3})["snow_state"]
        self.assertEqual(free["blocked_share"], 0.0)
        too_dark = analyze(self.days, today_sensors={"508": 0.0, "513": 0.0, "1477": 0.1})["snow_state"]
        self.assertEqual(too_dark["basis"], "history")

    def test_partly_blocked_day_is_kept_scaled_up(self) -> None:
        # one roof side (41 %) covered: the day stays a comparison day with its yield scaled to the whole plant
        self.days.append(make_day(date(2026, 12, 4), 60, 2.2, 2.05, sensors={"508": 1.37, "513": 0.08, "1477": 0.59}))
        r = analyze(self.days)
        self.assertAlmostEqual(r["blocked"]["2026-12-04"], 0.59, places=2)
        self.assertIn("2026-12-04", r["repaired"])
        kept = [d for d in r["kept"] if d["day"] == "2026-12-04"][0]
        self.assertAlmostEqual(kept["total"]["pv_yield"], 2.05 / 0.59, places=1)
        self.assertAlmostEqual(kept["remaining"]["pv_yield"], 1.025 / 0.59, places=1)

    def test_mostly_blocked_day_is_left_out(self) -> None:
        self.days.append(make_day(date(2026, 11, 28), 40, 1.9, 5.6, sensors={"508": 0.11, "513": 0.01, "1477": 5.5}))
        r = analyze(self.days)
        self.assertNotIn("2026-11-28", [d["day"] for d in r["kept"]])
        self.assertEqual(r["repaired"], {})

    def test_thaw_tomorrow(self) -> None:
        self.days.append(make_day(date(2026, 11, 30), 40, 1.9, 5.6, sensors={"508": 0.0, "513": 0.0, "1477": 5.5}))
        state = analyze(self.days, tomorrow_temp=8.0)["snow_state"]
        self.assertLess(state["factor_today"], 0.2)
        self.assertEqual(state["factor_tomorrow"], 1.0)


class ExpectedYieldTest(unittest.TestCase):
    def test_follows_similar_days(self) -> None:
        days = history(date(2026, 9, 1), 60)
        expected = hf.expected_total_yield(make_day(date(2026, 10, 31), 0, 9.0, 0.0), days, PARAMS, LAT)
        self.assertGreater(expected, 20.0)
        dark = hf.expected_total_yield(make_day(date(2026, 10, 31), 100, 9.0, 0.0), days, PARAMS, LAT)
        self.assertLess(dark, expected / 2)


class TodayPerformanceTest(unittest.TestCase):
    def test_snow_covered_when_factor_low_and_cold(self) -> None:
        perf = hf.summarize_today_performance(
            '{"factor": 0.15, "ratio": 0.108, "expected_so_far": 4.91, "actual_so_far": 0.53, "temp": 2.1}', "2026-11-27")
        self.assertEqual(perf["date"], "2026-11-27")
        self.assertTrue(perf["snow_covered"])

    def test_not_snow_when_warm_or_normal(self) -> None:
        self.assertFalse(hf.summarize_today_performance({"factor": 0.15, "temp": 8.0}, "2026-11-27")["snow_covered"])
        normal = hf.summarize_today_performance({"factor": 0.9, "temp": 1.0, "ratio": None}, "2026-11-27")
        self.assertFalse(normal["snow_covered"])
        self.assertIsNone(normal["ratio"])

    def test_nothing_to_evaluate(self) -> None:
        for rendered in ("0.0", "null", "", None, "None", {"temp": 1.0}, '{"factor": "nan", "temp": 1}'):
            self.assertIsNone(hf.summarize_today_performance(rendered, "2026-11-27"), rendered)


if __name__ == "__main__":
    unittest.main()
