import threading
import time
import logging

from .weather_engine import WeatherEngine

logger = logging.getLogger(__name__)
_last_warning_at = 0.0


def loop():

    global _last_warning_at

    while True:

        try:

            WeatherEngine("VABB").fetch()

        except Exception as e:
            now = time.monotonic()
            if now - _last_warning_at >= 300:
                logger.warning("Background NOAA weather refresh failed: %s", e)
                _last_warning_at = now

        time.sleep(60)


def start():

    threading.Thread(

        target=loop,

        daemon=True

    ).start()
