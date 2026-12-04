import re
from datetime import datetime, timezone

import requests

from app.weather.models import WeatherData
import app.weather.weather_store as store


class InvalidWeatherData(ValueError):
    """NOAA returned a body that cannot be used as a complete METAR."""


class WeatherEngine:
    def __init__(self, icao: str):
        self.icao = str(icao).upper().strip()

    def fetch(self):
        url = f"https://tgftp.nws.noaa.gov/data/observations/metar/stations/{self.icao}.TXT"
        response = requests.get(url, timeout=10)
        response.raise_for_status()
        weather = self.parse(response.text)
        with store.weather_cache_lock:
            store.last_known_weather[self.icao] = (weather, datetime.now(timezone.utc))
        return weather

    def parse(self, body):
        if not isinstance(body, str):
            raise InvalidWeatherData("NOAA response is not text")
        lines = [line.strip() for line in body.splitlines() if line.strip()]
        if len(lines) < 2:
            raise InvalidWeatherData("NOAA response is missing observation time or METAR")
        observation_time, metar = lines[0], lines[1]
        tokens = metar.split()
        if not tokens or tokens[0] != self.icao:
            raise InvalidWeatherData("NOAA response station does not match requested ICAO")
        wind = next((x for x in tokens if re.fullmatch(r"\d{3}(\d{2,3})(G\d{2,3})?KT|VRB\d{2,3}(G\d{2,3})?KT", x)), None)
        wind_match = re.fullmatch(r"(\d{3}|VRB)(\d{2,3})(G(\d{2,3}))?KT", wind or "")
        if not wind_match:
            raise InvalidWeatherData("METAR has no valid wind group")
        wind_direction = 0 if wind_match.group(1) == "VRB" else int(wind_match.group(1))
        wind_speed = int(wind_match.group(2))
        wind_gust = int(wind_match.group(4)) if wind_match.group(4) else None
        visibility_token = next((x for x in tokens if re.fullmatch(r"\d{4}", x)), None)
        if visibility_token is None:
            raise InvalidWeatherData("METAR has no valid visibility group")
        visibility = int(visibility_token)
        temp_group = next((x for x in tokens if re.fullmatch(r"M?\d{2}/M?\d{2}", x)), None)
        if temp_group is None:
            raise InvalidWeatherData("METAR has no valid temperature/dewpoint group")

        def signed(value):
            return -int(value[1:]) if value.startswith("M") else int(value)

        temperature, dewpoint = (signed(value) for value in temp_group.split("/"))
        qnh_group = next((x for x in tokens if re.fullmatch(r"Q\d{4}", x)), None)
        if qnh_group is None:
            raise InvalidWeatherData("METAR has no valid QNH group")
        qnh = int(qnh_group[1:])
        clouds = [x for x in tokens if re.fullmatch(r"(FEW|SCT|BKN|OVC)\d{3}([A-Z]{2,})?", x)]
        condition = "VMC"
        if any(x in tokens for x in ("FG", "FZFG")):
            condition = "FOG"
        elif "BR" in tokens:
            condition = "MIST"
        elif any(x.startswith(("TS",)) for x in tokens):
            condition = "THUNDERSTORM"
        elif any(x.startswith(("RA", "-RA", "+RA")) for x in tokens):
            condition = "RAIN"
        ceiling = min((int(match.group(1)) * 100 for cloud in clouds
                       if cloud.startswith(("BKN", "OVC"))
                       if (match := re.match(r"(?:BKN|OVC)(\d{3})", cloud))), default=99999)
        if visibility >= 8000 and ceiling > 3000:
            flight_category = "VFR"
        elif visibility >= 5000 and ceiling >= 1000:
            flight_category = "MVFR"
        elif visibility >= 1600 and ceiling >= 500:
            flight_category = "IFR"
        else:
            flight_category = "LIFR"
        return WeatherData(
            icao=self.icao, observation_time=observation_time, raw_metar=metar,
            wind_direction=wind_direction, wind_speed=wind_speed, wind_gust=wind_gust,
            visibility=visibility, clouds=clouds, temperature=temperature,
            dewpoint=dewpoint, qnh=qnh, condition=condition,
            flight_category=flight_category,
        )
