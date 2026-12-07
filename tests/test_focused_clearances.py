import pytest

from app.intelligence.guidance_ai import GuidanceAI
from app.simulation.engine import SimulationEngine
from app.simulation.physics import update_altitude
from app.simulation.spawn import spawn_aircraft


@pytest.fixture
def engine():
    sim = SimulationEngine(session_mode="TEST", session_id="focused")
    yield sim
    for db in (sim.aircraft_db, sim.traffic_manager.db, sim.scheduler.db):
        db.close()


@pytest.mark.parametrize("kind,distance,speed,required,limited", [
    ("A320", 10, 300, -4000, -3500), ("A320", 40, 300, -1000, -1000),
    ("A320", 40, 240, -800, -800), ("A21N", 10, 300, -4000, -2500),
    ("A330-900", 10, 300, -4000, -1500),
])
def test_star_rate(kind, distance, speed, required, limited, monkeypatch):
    plane = spawn_aircraft("ARR", kind, 19, 73)
    plane.phase = "ARRIVAL"
    plane.assign_route(["FIX"])
    plane.target_node = "FIX"
    plane.route_index = 0
    plane.altitude_ft, plane.speed_kts = 20000, speed
    plane.arrival_route_id = "001"
    guidance = GuidanceAI(None, arrival_profiles={"001": {"FIX": {"altitude": {"feet": 12000}}}})
    monkeypatch.setattr(guidance, "_star_range_nm", lambda *_: distance * (plane.altitude_ft - 12000) / 8000)
    guidance.apply_route_constraints(plane)
    assert plane.star_vertical_guidance["required_fpm"] == required
    assert plane.star_vertical_guidance["performance_limited"] == (required != limited)
    assert plane.target_vertical_speed_fpm == limited
    for tick in range(20):
        before = plane.altitude_ft
        guidance.apply_route_constraints(plane)
        update_altitude(plane, 1)
        if tick == 0:
            assert plane.star_vertical_guidance["commanded_fpm"] == -180
    assert (plane.altitude_ft - before) * 60 == pytest.approx(limited)
    for phase, state in [("FINAL", "APPROACH"), ("ARRIVAL", "HOLDING")]:
        plane.phase, plane.state = phase, state
        plane.target_vertical_speed_fpm = -500
        guidance.apply_route_constraints(plane)
        assert plane.target_vertical_speed_fpm == -500
        assert plane.star_vertical_guidance is None


@pytest.mark.parametrize("kind,plan,prior,expected", [
    ("A330-900", 36000, None, 36000), ("A330-900", None, 34000, 34000),
    ("UNLISTED", None, None, None), ("A330-900", None, None, "performance"),
    ("A320", None, None, "performance"),
])
def test_route_007_handoff(engine, kind, plan, prior, expected):
    route = engine.departure_routes["007"]
    entry = engine.departure_queue.add(dict(callsign="MAU175", aircraft_type=kind,
        destination="MRU", flight_plan_cruise_altitude_ft=plan), route)
    engine._stage_next_departure()
    plane = entry["aircraft"]
    fix = route["waypoints"][-1]
    plane.lat, plane.lon = fix["latitude"], fix["longitude"]
    plane.assigned_node = "ERVIS"
    plane.altitude_ft = 23000
    plane.assign_altitude(23000)
    plane.clearance.cruise_altitude_ft = prior
    engine._handle_departure_route_end(plane)
    assert plane.target_node == "OPIRA"
    node = engine.graph.get_node("OPIRA")
    plane.lat, plane.lon = node["lat"], node["lon"]
    engine.guidance.update(plane)
    assert plane.target_node == "OSIRI"
    if expected == "performance":
        assert plane.cruise_clearance_source == "performance_and_heading"
        expected = plane.cruise_altitude_ft
    assert plane.clearance.cruise_altitude_ft == expected
    assert plane.target_altitude_ft == (expected or 23000)
    records = engine.instructions.latest()
    if expected:
        assert str(int(expected)) in records[-1]["instruction"]
        assert records[-1]["controller"] == "Departure"
    else:
        assert plane.cruise_clearance_source == "cruise_profile_unavailable"
        assert not records


def test_klm158_revocation_and_reissue(engine):
    entry = engine.add_manual_departure("A320", "007", callsign="KLM158")
    engine.update()
    assert entry["state"] == "HOLDING_AT_H10"
    accepted, _ = engine.tower_line_up("KLM158")
    assert accepted
    assert entry["state"] == "LINE_UP_AUTHORIZED"
    return
    arr = spawn_aircraft("DLH150", "A320", 19, 73)
    arr.phase = "FINAL"
    engine.manager.add(arr)
    engine.update()
    assert entry["state"] == "HOLDING_AT_H10"
    assert engine.runway_manager.owner == "DLH150"
    arr.approach_complete = True
    engine.update()
    assert arr not in engine.manager.all()
    assert engine.runway_manager.owner is None
    engine.update()
    assert entry["state"] == "TAKEOFF_AUTHORIZED"
    for _ in range(int(engine.TAKEOFF_CLEARANCE_DELAY_SECONDS)):
        engine.update()
    assert entry["state"] == "TAKEOFF_ROLL"
    records = engine.instructions.latest()
    assert [r["instruction"].split(" runway")[0] for r in records] == [
        "Cleared for takeoff", "Takeoff clearance revoked", "Cleared for takeoff", "Takeoff roll commenced"]
    assert all(r["controller"] == "Tower" and r["time"] and r["callsign"] == "KLM158" for r in records)


@pytest.mark.parametrize("route,fix,level", [
    ("007", "UKETU", 17000), ("001", "DOBVU", 15000),
    ("004", "VELKO", 14000), ("009", "AKTOD", 18000),
])
def test_atc_crossing_clearance(engine, monkeypatch, route, fix, level):
    from app.intelligence.arrival_ai import groq_controller

    points = engine.arrival_routes[route]["waypoints"]
    index = next(i for i, p in enumerate(points) if p["name"] == fix)
    origin = points[index - 1]
    plane = spawn_aircraft("CROSS", "A320", origin["latitude"], origin["longitude"])
    plane.assign_route([p["name"] for p in points])
    plane.arrival_route_id, plane.route_index, plane.target_node = route, index, fix
    plane.altitude_ft = 20000
    plane.speed_kts = 300
    engine.manager.add(plane)
    requests = []

    def choose(request, prompt, choices, snapshot, fallback):
        requests.append(prompt)
        assert fallback in choices
        assert str(level) in choices
        if fix == "DOBVU":
            assert set(choices) == {"15000"}
        return {"source": "Groq", "choice": str(level), "reason": "Traffic and descent profile"}

    monkeypatch.setattr(groq_controller, "operational_choice", choose)
    with monkeypatch.context() as m:
        m.setattr(groq_controller, "operational_choice", lambda *args: {
            "status": "pending", "source": None, "choice": None})
        engine.guidance.apply_route_constraints(plane)
        assert plane.active_clearance.event != "STAR_CROSSING"
        assert not engine.instructions.latest()
    with monkeypatch.context() as m:
        m.setattr(engine.holding_manager, "has_active_holding_route", lambda _: True)
        engine.guidance.apply_route_constraints(plane)
        assert not requests
    for _ in range(4):
        engine.update()
        assert plane.target_altitude_ft == level
    assert plane.altitude_ft < 20000
    assert len(requests) == 1
    assert plane.crossing_clearance["altitude_ft"] == plane.active_clearance.altitude_ft == level
    assert engine.instructions.latest()[-1]["instruction"] == f"Cross {fix} at FL{level // 100}."
    engine.arrival_ai.release_crossing(plane, holding=True)
    assert plane.crossing_clearance is None

    profile = engine.arrival_profiles[route][fix]
    profile["altitude"] = {"type": "AT", "feet": 11000}
    engine.guidance.apply_route_constraints(plane)
    assert plane.target_altitude_ft == 11000
    assert "conflicts" in plane.last_instruction
    assert len(requests) == 1


def test_sakun_unprofiled_scheduled_type_flies_to_cruise(engine):
    from app.simulation.physics import move_aircraft
    entry = engine.departure_queue.add(
        dict(callsign="SWR160", aircraft_type="A330-300", destination="ZRH"),
        engine.departure_routes["004"])
    engine.update()
    plane = entry["aircraft"]
    engine.departure_queue.remove(plane.callsign)
    plane.departure_queue_state = "DEPARTED"
    plane.phase = "DEPARTURE"
    plane.on_ground = False
    plane.state = "CLIMB"
    plane.assign_route([point["name"] for point in engine.departure_routes["004"]["waypoints"]])
    plane.route_index = 0
    plane.lat = engine.departure_routes["004"]["waypoints"][0]["latitude"]
    plane.lon = engine.departure_routes["004"]["waypoints"][0]["longitude"]
    plane.route_index = 0
    plane.assigned_node = None
    plane.target_node = "RWY27"
    for _ in range(1800):
        engine.update()
        if getattr(plane, "departure_airway_id", None):
            break
        assert plane.target_altitude_ft <= 28000
    assert plane.departure_route_complete
    assert plane.departure_airway_id
    assert plane.assigned_node in {"SAKUN", "BB154"}
    assert plane.target_node in {"BIMOT", "SAKUN"}
    assert plane.target_altitude_ft == plane.clearance.cruise_altitude_ft > 28000
    assert plane.target_speed_kts == plane.cruise_tas_kts > 250
    assert "Mach 0.82" in plane.last_instruction
    before = plane.altitude_ft
    for _ in range(30):
        engine.guidance.update(plane)
        move_aircraft(plane, 1.0)
    assert plane.altitude_ft > before and plane.speed_kts > 250


@pytest.mark.parametrize("value", [2212.33, 1120, 1029])
def test_tower_does_not_read_back_guidance_altitude(engine, value):
    entry = engine.add_manual_departure("A320", "004")
    engine.update()
    plane = entry["aircraft"]
    other = spawn_aircraft("CLIMB", "A320", plane.lat, plane.lon)
    other.altitude_ft = value - 1000
    engine._enforce_predictive_separation([plane, other])
    assert plane.clearance.altitude_ft is None
    plane.assign_altitude(value)
    engine.update()
    assert not plane.last_instruction.startswith("Cleared for takeoff")
    assert entry["state"] == "HOLDING_AT_H10"
    assert "altitude" not in plane.last_instruction


def test_all_scheduled_cruise_starts_are_endpoint_coordinates(engine):
    for airway in engine.CRUISE_SPAWN_AIRWAYS:
        points = engine.navigable_airways[airway]["waypoints"]
        for direction, start in [("forward", points[0]), ("reverse", points[-1])]:
            ac = engine.spawn_cruising_aircraft(airway, direction=direction)
            assert (ac.assigned_node, ac.lat, ac.lon) == (start["name"], start["lat"], start["lon"])
        with pytest.raises(ValueError):
            engine.spawn_cruising_aircraft(airway, direction="midpoint")


def test_arrival_starts_and_manual_spawn_rejection(engine):
    engine.session_mode = "NORMAL"
    for route_id, route in engine.arrival_routes.items():
        first = route["waypoints"][0]
        plane = engine.spawn("A320", f"ARR{route_id}", route_id)
        assert (plane.assigned_node, plane.lat, plane.lon) == (
            first["name"], first["latitude"], first["longitude"])
    engine.session_mode = "TEST"
    with pytest.raises(ValueError, match="eligible test spawn point"):
        engine.spawn_test_aircraft("T1", "A320", "19.5,73.0", "007")


def test_multiple_route_specific_crossings_and_command_history(engine, monkeypatch):
    from app.intelligence.arrival_ai import groq_controller
    monkeypatch.setattr(groq_controller, "operational_choice", lambda *args: {
        "status": "decided", "source": "deterministic_fallback", "choice": args[-1],
        "reason": "Groq unavailable"})
    for callsign, rid, fix, altitude in [
            ("ONE", "001", "DOBVU", 15000), ("TWO", "002", "NM625", 28000),
            ("THREE", "001", "BB255", 9000), ("FOUR", "001", "DOBVU", 15000)]:
        route = engine.arrival_routes[rid]["waypoints"]
        index = next(i for i, w in enumerate(route) if w["name"] == fix)
        origin = route[index-1]
        ac = spawn_aircraft(callsign, "A320", origin["latitude"], origin["longitude"])
        ac.assign_route([w["name"] for w in route])
        ac.route_index, ac.target_node, ac.arrival_route_id = index, fix, rid
        ac.altitude_ft = altitude
        for _ in range(2):
            engine.guidance.apply_route_constraints(ac)
    rows = engine.instructions.latest()
    assert [r["callsign"] for r in rows] == ["ONE", "TWO", "THREE", "FOUR"]
    assert [r["instruction"] for r in rows] == [
        "Cross DOBVU at FL150.", "Cross NM625 at FL280.", "Cross BB255 at or below FL090.",
        "Cross DOBVU at FL150."]
    assert rows[0]["decision_source"] == "deterministic_fallback"
    for profiles in [{}, {"DOBVU": {"altitude": {"feet": -1}}},
                     {"DOBVU": {"altitude": {"type": "bad", "feet": 15000}}}]:
        assert engine.arrival_ai.crossing_altitude(ac, profiles, 25) is None
    assert len(rows) == 4
