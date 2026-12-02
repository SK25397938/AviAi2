import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import WebSocketDisconnect

from app.simulation import engine
from app.simulation.clock import SimulationClock


def test_constraint_warning_includes_operator_and_units(caplog):
    plane = SimpleNamespace(callsign="DEP1", assigned_node="FIX", speed_kts=255.3,
                            altitude_ft=0, departure_profile=[{
                                "waypoint": "FIX", "pub_speed_constraint": {
                                    "operator": "<=", "value": 250, "unit": "kt"}}])
    engine.SimulationEngine._validate_departure_fix_constraints(None, plane)
    assert "actual=255.3 kt required=<= 250.0 kt" in caplog.text


def test_disabled_opensky_starts_only_publisher_and_delivers_synthetic_traffic(tmp_path, monkeypatch):
    from app.api import simulation
    from app.simulation.world import SimulationWorld
    with patch("app.weather.weather_loop.start"):
        from app import main

    # Give the normal generator and scheduler their own shared, freshly seeded database.
    traffic_path = str(tmp_path / "traffic.sqlite")
    scheduler = engine.TrafficScheduler
    manager = engine.TrafficManager
    aircraft_db = engine.AircraftDatabase
    monkeypatch.setattr(engine, "TrafficScheduler", lambda: scheduler(database_path=traffic_path))
    monkeypatch.setattr(engine, "TrafficManager", lambda **kw: manager(database_path=traffic_path))
    monkeypatch.setattr(engine, "AircraftDatabase", lambda path: aircraft_db(":memory:"))
    world = SimulationWorld()
    clock = SimulationClock()
    # Advance over the first scheduled departure and initial arrival delay.
    clock.pending_seconds = 20
    monkeypatch.setattr(simulation, "simulation_clock", clock)
    monkeypatch.setattr(engine, "simulation_clock", clock)
    monkeypatch.setattr("app.simulation.world.simulation_clock", clock)
    monkeypatch.setattr(simulation, "simulation_world", world)
    monkeypatch.setattr(simulation, "latest_snapshot", None)
    monkeypatch.setattr(main, "OPENSKY_ENABLED", False)
    monkeypatch.setattr(main, "load_airports", lambda path: None)

    async def exercise():
        socket = SimpleNamespace(accept=AsyncMock(), send_text=AsyncMock(side_effect=WebSocketDisconnect))
        await main.startup()
        try:
            assert main.app.state.opensky_task is None
            await asyncio.wait_for(simulation.simulation_ws(socket), 10)
            state = json.loads(socket.send_text.await_args.args[0])
            assert {"ARRIVAL", "DEPARTURE"} <= {ac["phase"] for ac in state["aircraft"]}
            assert {a.callsign for a in world.get_all_aircraft()} == {a["callsign"] for a in state["aircraft"]}
        finally:
            await main.stop_simulation()

    asyncio.run(exercise())
