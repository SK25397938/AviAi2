from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from pathlib import Path
import asyncio
from app.api import flights, ai, simulation, semantics
from app.api.airport import router as airport_router
from app.api.weather import router as weather_router
from app.api.weather_control import router as weather_control_router
from app.api.navigation import router as navigation_router
from app.core.config import OPENSKY_ENABLED
from app.weather.weather_loop import start as start_weather
from app.intelligence.airports import load_airports
ROOT_DIR = Path(__file__).resolve().parent.parent
app = FastAPI()
start_weather()
app.include_router(flights.router, prefix="/flights")
app.include_router(ai.router, prefix="/ai")
app.include_router(semantics.router)
app.include_router(simulation.router, prefix="/simulation")
app.include_router(airport_router)
app.include_router(weather_router)
app.include_router(navigation_router)
app.include_router(weather_control_router)
app.mount(
    "/static",
    StaticFiles(directory=ROOT_DIR / "app" / "static"),
    name="static"
)
app.mount(
    "/ui",
    StaticFiles(directory=ROOT_DIR / "static", html=True),
    name="ui"
)
app.mount(
    "/map",
    StaticFiles(directory=ROOT_DIR / "static", html=True),
    name="map"
)

@app.get("/health")
async def health():
    return {
        "status": "ok"
    }

@app.on_event("startup")
async def startup():
    world = simulation.simulation_world
    if world.predictions.closed:
        from app.simulation.trajectory_prediction import PredictionCoordinator
        world.predictions = PredictionCoordinator()
    simulation.simulation_clock.start()
    app.state.world_publisher = asyncio.create_task(simulation.publish_world())
    load_airports("data/airports.csv")
    app.state.opensky_task = None
    if OPENSKY_ENABLED:
        from app.ingest.opensky_async import ingest_opensky
        app.state.opensky_task = asyncio.create_task(ingest_opensky())

@app.on_event("shutdown")
async def stop_simulation():
    tasks = [app.state.world_publisher]
    if app.state.opensky_task is not None:
        tasks.append(app.state.opensky_task)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await asyncio.to_thread(simulation.simulation_world.predictions.close)
