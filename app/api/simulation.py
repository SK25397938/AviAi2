import logging
import json
from functools import lru_cache
from pathlib import Path
from typing import Optional
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from app.simulation.clock import simulation_clock
from app.simulation.world import simulation_world
from app.simulation.async_runner import SimulationRunner
from app.simulation.airport.loader import AirportLoader
from app.navigation.loader import load_mumbai_fir_airways
from app.aircraft.aircraft_type import AIRCRAFT_PERFORMANCE
from app.simulation.atc_operations import atc_operations
from app.simulation.atc_communication import atc_communication
from fastapi import WebSocket, WebSocketDisconnect
import asyncio
router = APIRouter()
simulation_runner = SimulationRunner()
logger = logging.getLogger(__name__)
MUMBAI_FIR_AIRWAY_MAP_CONFIG = (
    Path(__file__).resolve().parents[1] / "config" / "mumbai_fir_airway_map.json"
)


def _airway_map_dataset():
    """Load current map geometry independently from graph and traffic state."""
    return load_mumbai_fir_airways()


@lru_cache(maxsize=1)
def _airway_map_config():
    """Return the explicit display allowlist, independent of navigation/traffic."""
    with MUMBAI_FIR_AIRWAY_MAP_CONFIG.open(encoding="utf-8") as file:
        payload = json.load(file)
    airways = payload.get("render_airways") if isinstance(payload, dict) else None
    if not isinstance(airways, list) or any(
        not isinstance(airway, str) or not airway.strip() for airway in airways
    ):
        raise ValueError("Mumbai FIR airway map config must define a render_airways list")
    if len(set(airways)) != len(airways):
        raise ValueError("Mumbai FIR airway map config contains duplicate airway IDs")
    return list(airways)


async def _world_state():
    return await simulation_runner.run(simulation_world.get_state)


def _holding_pattern_payload():
    manager = simulation_world.engine.holding_manager
    patterns = []
    for route in manager.holding_routes:
        waypoints = manager.racetrack_waypoints(route)
        if not waypoints:
            continue
        adaptive = route.get("adaptive_leg_length_nm")
        short_waypoints = []
        if isinstance(adaptive, dict) and adaptive.get("enabled") is True:
            try:
                short_leg = float(adaptive["short_nm"])
                standard_leg = float(route["leg_length_nm"])
                if 0 < short_leg < standard_leg:
                    short_route = dict(route)
                    short_route["leg_length_nm"] = short_leg
                    short_waypoints = manager.racetrack_waypoints(short_route)
            except (KeyError, TypeError, ValueError):
                short_waypoints = []
        if not short_waypoints:
            short_waypoints = waypoints
        patterns.append({
            "holding_route_id": route.get("id"),
            "fix": route.get("fix", route.get("trigger_waypoint")),
            "synthetic": route.get("synthetic") is True or route.get("published") is False,
            "status": route.get("status", "PUBLISHED"),
            "coordinates": [[point["longitude"], point["latitude"]] for point in waypoints],
            "short_coordinates": [[point["longitude"], point["latitude"]] for point in short_waypoints],
        })
    return {"patterns": patterns}


def _mumbai_fir_airway_payload():
    """Build map features from each source-ordered airway waypoint sequence."""
    try:
        dataset = _airway_map_dataset()
    except (OSError, ValueError) as error:
        logger.error("Mumbai FIR airway map data unavailable: %s", error)
        dataset = {"airways": []}
    try:
        requested_airways = _airway_map_config()
    except (OSError, ValueError) as error:
        logger.error("Mumbai FIR airway map selection unavailable: %s", error)
        requested_airways = []
    requested_set = set(requested_airways)
    records = {
        airway.get("airway"): airway
        for airway in dataset.get("airways", [])
        if isinstance(airway, dict) and airway.get("airway") in requested_set
    }

    connection_features = []
    waypoint_features = {}
    fix_locations = {}
    rendered_airways = []
    unrendered_airways = []
    waypoint_record_count = 0
    for airway_id in requested_airways:
        airway = records.get(airway_id)
        if (airway is None
                or airway.get("waypoint_sequence_ordered") is not True
                or airway.get("sequence_status") != "ordered_in_source"):
            unrendered_airways.append(airway_id)
            continue

        points = airway.get("waypoints", [])
        if len(points) < 2:
            unrendered_airways.append(airway_id)
            continue

        # Use the validated source waypoint list directly. Each feature is one
        # complete route, so graph node collisions cannot reorder or truncate it.
        coordinates = [[point["lon"], point["lat"]] for point in points]
        waypoint_names = [point["name"] for point in points]
        connection_features.append({
            "type": "Feature",
            "properties": {
                "airway": airway_id,
                "airway_ids": [airway_id],
                "airway_label": airway_id,
                "waypoint_names": waypoint_names,
                "sequence_status": airway["sequence_status"],
                "source_note": airway.get("source_note", ""),
            },
            "geometry": {"type": "LineString", "coordinates": coordinates},
        })
        rendered_airways.append(airway_id)
        waypoint_record_count += len(points)

        for point in points:
            name = point["name"]
            lon, lat = point["lon"], point["lat"]
            location_key = (name, lon, lat)
            item = waypoint_features.setdefault(location_key, {
                "type": "Feature",
                "properties": {"name": name, "airway_ids": []},
                "geometry": {"type": "Point", "coordinates": [lon, lat]},
            })
            item["properties"]["airway_ids"].append(airway_id)
            fix_locations.setdefault(name, {}).setdefault((lon, lat), set()).add(airway_id)

    for feature in waypoint_features.values():
        feature["properties"]["airway_ids"] = sorted(set(feature["properties"]["airway_ids"]))

    conflict_features = []
    for waypoint_name, locations in fix_locations.items():
        if len(locations) < 2:
            continue
        existing_lon, existing_lat = next(iter(locations))
        for (lon, lat), airway_ids in locations.items():
            if (lon, lat) == (existing_lon, existing_lat):
                continue
            conflict_features.append({
                "type": "Feature",
                "properties": {
                    "airway": ", ".join(sorted(airway_ids)),
                    "waypoint": waypoint_name,
                    "existing_lat": existing_lat,
                    "existing_lon": existing_lon,
                    "incoming_lat": lat,
                    "incoming_lon": lon,
                    "status": "Source records disagree on this fix coordinate; source geometry is shown unchanged",
                },
                "geometry": {"type": "Point", "coordinates": [lon, lat]},
            })

    return {
        "connections": {"type": "FeatureCollection", "features": connection_features},
        "waypoints": {"type": "FeatureCollection", "features": list(waypoint_features.values())},
        "conflicts": {"type": "FeatureCollection", "features": conflict_features},
        "requested_airways": requested_airways,
        "rendered_airways": rendered_airways,
        "unrendered_airways": unrendered_airways,
        "summary": {
            "requested_airways": len(requested_airways),
            "rendered_airways": len(rendered_airways),
            "unrendered_airways": unrendered_airways,
            "connection_features": len(connection_features),
            "waypoint_records": waypoint_record_count,
            "waypoint_features": len(waypoint_features),
            "coordinate_conflicts": len(conflict_features),
        },
    }

airport_loader = AirportLoader("VABB")


class TestSpawnRequest(BaseModel):
    session_id: str
    node: str
    route_id: str


class TestSessionRequest(BaseModel):
    session_id: str


class TestRemoveRequest(BaseModel):
    session_id: str
    callsign: str


class TestDepartureRequest(BaseModel):
    session_id: str
    aircraft_type: str
    route_id: str


class AtcStartRequest(BaseModel):
    callsign: Optional[str] = None
    mode: str
    intent: Optional[str] = None


class AtcReadbackRequest(BaseModel):
    transaction_id: str
    event_id: str
    transcript: str


class AtcCancelRequest(BaseModel):
    transaction_id: str
    reason: str = "Cancelled by operator"


class AtcAcknowledgementRequest(BaseModel):
    event_id: str
    acknowledged: bool


class TowerAircraftRequest(BaseModel):
    callsign: str
    destination: str = "H10"


@router.post("/test-session")
async def enter_test_session():
    try:
        return await simulation_runner.run(simulation_world.enter_test_session)
    except Exception as error:
        raise HTTPException(status_code=500, detail=str(error))


@router.delete("/test-session")
async def exit_test_session(request: TestSessionRequest):
    try:
        return await simulation_runner.run(simulation_world.exit_test_session, request.session_id)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error))


@router.get("/test-session/nodes")
async def test_spawn_nodes():
    def get_nodes():
        if simulation_world.session_mode != "TEST":
            raise ValueError("Test session is not active")
        return {**simulation_world.get_session_state(), "nodes": simulation_world.engine.test_spawn_nodes()}
    try:
        return await simulation_runner.run(get_nodes)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error))


@router.post("/test-session/spawn")
async def spawn_test_aircraft(request: TestSpawnRequest):
    try:
        aircraft = await simulation_runner.run(
            simulation_world.spawn_random_test_aircraft,
            request.session_id, request.node, request.route_id,
        )
        state = await simulation_runner.run(simulation_world.get_session_state)
        return {"callsign": aircraft.callsign, **state}
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error))


@router.delete("/test-session/aircraft")
async def remove_test_aircraft(request: TestRemoveRequest):
    try:
        return await simulation_runner.run(
            simulation_world.remove_test_aircraft, request.session_id, request.callsign,
        )
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error))


@router.get("/test-session/departures")
async def test_departure_options():
    def options():
        if simulation_world.session_mode != "TEST":
            raise ValueError("Test session is not active")
        engine = simulation_world.engine
        return {
            **simulation_world.get_session_state(),
            "aircraft_types": sorted(AIRCRAFT_PERFORMANCE),
            "routes": [{"route_id": route["route_id"], "name": route.get("name", route["route_id"])}
                       for route in engine.departure_routes.values()
                       if route.get("waypoints") and str(route.get("runway", engine.runway.ident)).upper()
                       == str(engine.runway.ident).upper()],
        }
    try:
        return await simulation_runner.run(options)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error))


@router.post("/test-session/departures")
async def add_test_departure(request: TestDepartureRequest):
    try:
        entry = await simulation_runner.run(
            simulation_world.add_test_departure, request.session_id,
            request.aircraft_type, request.route_id,
        )
        return {"callsign": entry["callsign"], "queue_position": len(simulation_world.engine.departure_queue.entries())}
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error))


@router.delete("/test-session/departures")
async def remove_test_departure(request: TestRemoveRequest):
    try:
        removed = await simulation_runner.run(
            simulation_world.remove_test_departure, request.session_id, request.callsign,
        )
        return {"removed": removed}
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error))
@router.get("/status")
async def simulation_status():
    return simulation_clock.get_state()

@router.get("/state")
async def simulation_state():
    return await _world_state()


@router.post("/tower/lineup")
async def tower_lineup(request: TowerAircraftRequest):
    accepted, reason = await simulation_runner.run(
        simulation_world.engine.tower_line_up, request.callsign)
    if not accepted:
        raise HTTPException(status_code=409, detail=reason)
    return await _world_state()


@router.post("/tower/taxi")
async def tower_taxi(request: TowerAircraftRequest):
    accepted, reason = await simulation_runner.run(
        simulation_world.engine.tower_taxi_clearance,
        request.callsign, request.destination)
    if not accepted:
        raise HTTPException(status_code=409, detail=reason)
    return await _world_state()


@router.post("/tower/takeoff")
async def tower_takeoff(request: TowerAircraftRequest):
    accepted, reason = await simulation_runner.run(
        simulation_world.engine.tower_takeoff_clearance, request.callsign)
    if not accepted:
        raise HTTPException(status_code=409, detail=reason)
    return await _world_state()


@router.post("/atc/transactions")
async def start_atc_transaction(request: AtcStartRequest):
    try:
        def start():
            return atc_operations.start(simulation_world.engine, request.callsign,
                                        request.mode, request.intent)
        return await simulation_runner.run(start)
    except RuntimeError as error:
        raise HTTPException(status_code=409, detail=str(error))
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))


@router.get("/atc/transactions/active")
async def get_active_atc_transaction():
    def poll():
        transaction = atc_operations.poll(simulation_world.engine)
        return {**atc_operations.snapshot(simulation_world.engine),
                "active_transaction": transaction}
    return await simulation_runner.run(poll)


@router.post("/atc/transactions/readback")
async def submit_atc_readback(request: AtcReadbackRequest):
    try:
        return await simulation_runner.run(
            lambda: atc_operations.submit_readback(
                simulation_world.engine, request.transaction_id,
                request.event_id, request.transcript,
            ),
        )
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error))


@router.delete("/atc/transactions/active")
async def cancel_atc_transaction(request: AtcCancelRequest):
    try:
        return await simulation_runner.run(
            atc_operations.cancel, request.transaction_id, request.reason,
        )
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error))


@router.post("/atc/commands/{command_id}/acknowledgement")
async def acknowledge_atc_command(command_id: str, request: AtcAcknowledgementRequest):
    try:
        return await simulation_runner.run(
            atc_communication.acknowledge, command_id, request.acknowledged,
            request.event_id, "OPERATOR",
        )
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error))


@router.get("/atc/communication")
async def atc_communication_state():
    return await simulation_runner.run(
        atc_communication.snapshot, simulation_world.engine,
    )

@router.get("/holding-patterns")
async def holding_pattern_visualization():
    return await simulation_runner.run(_holding_pattern_payload)


@router.get("/mumbai-fir-airways")
async def mumbai_fir_airway_visualization():
    return await simulation_runner.run(_mumbai_fir_airway_payload)

@router.get("/airport")
async def simulation_airport():
    airport = airport_loader.load()

    return {
        "icao": airport.icao,
        "iata": airport.iata,
        "name": airport.name,
        "latitude": airport.latitude,
        "longitude": airport.longitude,
        "elevation_ft": airport.elevation_ft,
        "runways": [
            {
                "id": runway.id,
                "designator": runway.designator,
                "opposite_designator": runway.opposite_designator,
                "length_m": runway.length_m,
                "width_m": runway.width_m,
                "surface": runway.surface,
                "coordinates": runway.coordinates,
                "active": runway.active
            }
            for runway in airport.runways
        ],
        "taxiways": [
            {
                "id": taxiway.id,
                "name": taxiway.name,
                "coordinates": taxiway.coordinates,
                "direction": taxiway.direction,
                "status": taxiway.status
            }
            for taxiway in airport.taxiways
        ],
        "stands": [
            {
                "id": stand.id,
                "name": stand.name,
                "latitude": stand.latitude,
                "longitude": stand.longitude,
                "terminal": stand.terminal,
                "status": stand.status
            }
            for stand in airport.stands
        ],
        "holding_points": [
            {
                "id": point.id,
                "name": point.name,
                "latitude": point.latitude,
                "longitude": point.longitude,
                "runway": point.runway,
                "taxiway": point.taxiway
            }
            for point in airport.holding_points
        ]
    }

@router.post("/start")
async def start_simulation():
    await simulation_runner.run(simulation_clock.start)
    return await _world_state()

@router.post("/pause")
async def pause_simulation():
    await simulation_runner.run(simulation_clock.pause)
    return await _world_state()

@router.post("/resume")
async def resume_simulation():
    await simulation_runner.run(simulation_clock.resume)
    return await _world_state()

@router.post("/speed/{speed}")
async def set_simulation_speed(speed: float):
    try:
        await simulation_runner.run(simulation_clock.set_speed, speed)
        return await _world_state()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

def _advance_and_snapshot():
    simulation_clock.advance(simulation_world.update)
    return json.dumps(simulation_world.get_state(), separators=(",", ":"))


async def publish_world():
    global latest_snapshot
    while True:
        try:
            latest_snapshot = await simulation_runner.run(_advance_and_snapshot)
        except Exception:
            logger.exception("Simulation snapshot update failed")
        await asyncio.sleep(0.11)


latest_snapshot = None


@router.websocket("/ws")
async def simulation_ws(websocket: WebSocket):
    await websocket.accept()
    previous = None
    try:
        while True:
            snapshot = latest_snapshot
            if snapshot is not None and snapshot is not previous:
                await websocket.send_text(snapshot)
                previous = snapshot
            await asyncio.sleep(0.11)
    except WebSocketDisconnect:
        return
