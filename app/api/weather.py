import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import JSONResponse
import requests

import app.weather.weather_store as store
from app.weather.weather_engine import InvalidWeatherData, WeatherEngine
from app.weather.runway_selector import RunwaySelector
from app.weather.atis_generator import AtisGenerator

router = APIRouter()
logger = logging.getLogger(__name__)
_last_failure_log = {}


def _unavailable(reason):
    return JSONResponse(status_code=503, content={
        "status": "unavailable", "weather": None, "runway": None, "atis": None,
        "freshness": {"source": "none", "age_seconds": None}, "reason": reason,
    })


@router.get("/weather/{icao}")
def weather(icao: str):
    code = icao.upper().strip()
    airport_file = Path(f"data/airports/{code}.json")
    with open(airport_file, encoding="utf-8") as f:
        airport = json.load(f)
    now = datetime.now(timezone.utc)
    weather_data = None
    source = "LIVE"
    cached_at = now
    if store.live_weather:
        try:
            weather_data = WeatherEngine(code).fetch()
        except (requests.exceptions.Timeout, requests.exceptions.RequestException,
                InvalidWeatherData, ValueError, TypeError) as exc:
            cached = None
            with store.weather_cache_lock:
                cached = store.last_known_weather.get(code)
            reason = ("timeout" if isinstance(exc, requests.exceptions.Timeout) else
                      "request_error" if isinstance(exc, requests.exceptions.RequestException) else
                      "invalid_response")
            previous_log = _last_failure_log.get(code)
            if previous_log is None or (now - previous_log).total_seconds() >= 60:
                logger.warning("NOAA weather unavailable for %s (%s): %s", code, reason, exc)
                _last_failure_log[code] = now
            if cached:
                weather_data, cached_at = cached
                source = "CACHE"
            else:
                return _unavailable(reason)
    else:
        weather_data = store.custom_weather
        source = "CUSTOM"
        if weather_data is None:
            return _unavailable("custom_weather_not_configured")
    runway = RunwaySelector(weather_data, airport["runways"]).select()
    atis = AtisGenerator().generate(weather_data, runway)
    age = max(0.0, (now - cached_at).total_seconds()) if source == "CACHE" else 0.0
    return {
        "status": "available" if source != "CACHE" else "stale_fallback",
        "weather": weather_data.model_dump(), "runway": runway.model_dump(),
        "atis": atis.model_dump(),
        "freshness": {"source": source, "age_seconds": age,
                      "observed_at": weather_data.observation_time,
                      "fetched_at": cached_at.isoformat() if source == "CACHE" else now.isoformat()},
    }
