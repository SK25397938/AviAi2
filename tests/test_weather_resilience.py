import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import requests

from app.api import weather as weather_api
from app.weather.weather_engine import InvalidWeatherData, WeatherEngine
import app.weather.weather_store as store


METAR = "2026/12/04 10:00\nVABB 041000Z 27012G20KT 6000 FEW020 28/20 Q1013 NOSIG"


class WeatherResilienceTests(unittest.TestCase):
    def setUp(self):
        self.old_live = store.live_weather
        self.old_cache = dict(store.last_known_weather)
        store.last_known_weather.clear()
        store.live_weather = True

    def tearDown(self):
        store.live_weather = self.old_live
        store.last_known_weather.clear()
        store.last_known_weather.update(self.old_cache)

    @patch("app.weather.weather_engine.requests.get")
    def test_successful_noaa_response_is_parsed_and_cached(self, get):
        get.return_value = Mock(text=METAR, raise_for_status=Mock())
        result = WeatherEngine("VABB").fetch()
        self.assertEqual(result.wind_direction, 270)
        self.assertEqual(result.wind_gust, 20)
        self.assertIn("VABB", store.last_known_weather)

    def test_invalid_or_incomplete_response_is_rejected(self):
        for body in ("", "time only\n", "time\nVABB 041000Z 27012KT"):
            with self.subTest(body=body), patch("app.weather.weather_engine.requests.get") as get:
                get.return_value = Mock(text=body, raise_for_status=Mock())
                with self.assertRaises(InvalidWeatherData):
                    WeatherEngine("VABB").fetch()

    def test_api_uses_stale_cache_for_timeout_and_marks_freshness(self):
        cached = WeatherEngine("VABB").parse(METAR)
        store.last_known_weather["VABB"] = (cached, datetime.now(timezone.utc))
        with patch("app.api.weather.Path.open", create=True) as open_file, \
             patch("builtins.open", unittest.mock.mock_open(read_data='{"runways":[{"ref":"27/09"}]}')), \
             patch("app.api.weather.WeatherEngine.fetch", side_effect=requests.exceptions.ReadTimeout("slow")):
            response = weather_api.weather("VABB")
        self.assertEqual(response["status"], "stale_fallback")
        self.assertEqual(response["freshness"]["source"], "CACHE")
        self.assertIsNotNone(response["freshness"]["age_seconds"])

    def test_connection_error_and_http_error_use_cached_weather(self):
        cached = WeatherEngine("VABB").parse(METAR)
        store.last_known_weather["VABB"] = (cached, datetime.now(timezone.utc))
        for error in (requests.exceptions.ConnectionError("offline"),
                      requests.exceptions.HTTPError("500")):
            with self.subTest(error=type(error).__name__), \
                 patch("builtins.open", unittest.mock.mock_open(read_data='{"runways":[{"ref":"27/09"}]}')), \
                 patch("app.api.weather.WeatherEngine.fetch", side_effect=error):
                response = weather_api.weather("VABB")
                self.assertEqual(response["status"], "stale_fallback")
                self.assertEqual(response["freshness"]["source"], "CACHE")

    def test_api_returns_structured_unavailable_without_cache(self):
        with patch("builtins.open", unittest.mock.mock_open(read_data='{"runways":[{"ref":"27/09"}]}')), \
             patch("app.api.weather.WeatherEngine.fetch", side_effect=requests.exceptions.ConnectionError("offline")):
            response = weather_api.weather("VABB")
        self.assertEqual(response.status_code, 503)
        self.assertIn('"status":"unavailable"', response.body.decode())

    def test_http_error_uses_same_cache_fallback(self):
        with patch("app.weather.weather_engine.requests.get") as get:
            get.return_value = Mock(raise_for_status=Mock(side_effect=requests.exceptions.HTTPError("500")))
            with self.assertRaises(requests.exceptions.HTTPError):
                WeatherEngine("VABB").fetch()


if __name__ == "__main__":
    unittest.main()
