from .models import WeatherData
from threading import RLock

live_weather = True
custom_weather: WeatherData | None = None
last_known_weather: dict[str, tuple[WeatherData, object]] = {}
weather_cache_lock = RLock()
