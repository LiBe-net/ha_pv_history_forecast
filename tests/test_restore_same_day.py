"""Restart behaviour of the smoothing (needs Home Assistant, runs in ./run-checks.sh)."""
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

try:
    import homeassistant.util.dt as dt_util
    from custom_components.pv_history_forecast import sensor
except ImportError:  # pragma: no cover - plain Python without Home Assistant
    sensor = None


@unittest.skipIf(sensor is None, "Home Assistant not installed")
class RestoreSameDayTest(unittest.TestCase):
    def state(self, value: str, when: datetime) -> SimpleNamespace:
        return SimpleNamespace(state=value, last_updated=dt_util.as_utc(when))

    def test_state_from_today_continues_smoothing(self) -> None:
        now = dt_util.now()
        restored = sensor._restored_same_day_ema_time(self.state("5.4", now - timedelta(minutes=3)))
        self.assertIsNotNone(restored)
        self.assertEqual(restored.date(), datetime.now().date())

    def test_state_from_yesterday_is_a_new_day(self) -> None:
        now = dt_util.now()
        self.assertIsNone(sensor._restored_same_day_ema_time(self.state("5.4", now - timedelta(days=1, minutes=1))))

    def test_unknown_or_text_is_ignored(self) -> None:
        now = dt_util.now()
        self.assertIsNone(sensor._restored_same_day_ema_time(self.state("unknown", now)))
        self.assertIsNone(sensor._restored_same_day_ema_time(self.state("abc", now)))
        self.assertIsNone(sensor._restored_same_day_ema_time(None))


@unittest.skipIf(sensor is None, "Home Assistant not installed")
class TodayPerformanceKeptTest(unittest.TestCase):
    """After sunset nothing can be evaluated; the last value of the day must stay."""

    def run_update(self, fake, rendered: str, day: str) -> dict:
        from unittest.mock import patch

        class FakeTemplate:
            def __init__(self, *_args):
                pass

            def async_render(self, *_args, **_kwargs):
                return rendered

        data: dict = {"daily_summary": []}
        with patch.object(sensor, "Template", FakeTemplate):
            sensor.SQLPVForecastSensor._update_today_performance(fake, data, day, 100.0)
        return data

    def test_daytime_value_survives_the_evening(self) -> None:
        fake = SimpleNamespace(hass=SimpleNamespace(config=SimpleNamespace(latitude=47.9)), _retune_params={},
                               _today_performance=None)
        day = self.run_update(fake, '{"factor": 0.15, "ratio": 0.1, "expected_so_far": 9.1, "actual_so_far": 0.96, "temp": 1.3}', "2026-11-27")
        self.assertTrue(day["today_performance"]["snow_covered"])
        evening = self.run_update(fake, "0.0", "2026-11-27")
        self.assertEqual(evening["today_performance"]["factor"], 0.15)
        next_day = self.run_update(fake, "0.0", "2026-11-28")
        self.assertNotIn("today_performance", next_day)


if __name__ == "__main__":
    unittest.main()
