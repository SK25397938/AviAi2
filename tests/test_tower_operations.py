from types import SimpleNamespace

import pytest

from app.simulation.engine import SimulationEngine
from app.simulation.atc_operations import AtcOperations
from app.simulation.tower_runway_prediction import (
    arrival_app03_prediction, departure_availability, departure_occupancy_seconds,
)


def make_engine():
    return SimulationEngine(session_mode="TEST", session_id="tower-test")


def close_engine(engine):
    for resource in (engine.aircraft_db, engine.traffic_manager.db, engine.scheduler.db):
        resource.close()


def test_tower_rejects_lineup_when_runway_occupied():
    engine = make_engine()
    try:
        entry = engine.add_manual_departure("A320", next(iter(engine.departure_routes)))
        engine._stage_next_departure()
        plane = entry["aircraft"]
        plane.state = entry["state"] = "HOLDING_AT_H10"
        engine.runway_manager.acquire("ARR1", "ARRIVAL")
        accepted, reason = engine.tower_line_up(plane.callsign)
        assert not accepted
        assert "occupied" in reason
        assert plane.state == "HOLDING_AT_H10"
    finally:
        close_engine(engine)


def test_h10_departure_route_uses_existing_edges_to_verified_n1_node_910():
    engine = make_engine()
    try:
        plane = SimpleNamespace(lat=engine.departure_h10["lat"], lon=engine.departure_h10["lon"])
        route = engine._tower_taxi_route(plane, "RUNWAY")
        assert route[0] == engine.taxi_holding_points["H10"]
        assert route[-1] == 910
        assert all(right in engine.taxi_graph.neighbors(left)
                   for left, right in zip(route, route[1:]))
        assert engine._tower_taxi_route(plane, "H10") == []
    finally:
        close_engine(engine)


def test_h10_departure_can_line_up_via_verified_n1_geometry():
    engine = make_engine()
    try:
        entry = engine.add_manual_departure("A320", next(iter(engine.departure_routes)))
        engine._stage_next_departure()
        plane = entry["aircraft"]
        accepted, reason = engine.tower_line_up(plane.callsign)
        assert accepted, reason
        assert entry["state"] == "LINE_UP_AUTHORIZED"
        assert plane.state == "LINE_UP_AUTHORIZED"
        assert plane.tower_departure_connector["source_nodes"] == [129, 910]
        assert engine.runway_manager.owner is None
    finally:
        close_engine(engine)


def test_h10_line_up_still_rejects_aircraft_outside_configured_position():
    engine = make_engine()
    try:
        entry = engine.add_manual_departure("A320", next(iter(engine.departure_routes)))
        engine._stage_next_departure()
        plane = entry["aircraft"]
        plane.lon += 0.01
        accepted, reason = engine.tower_line_up(plane.callsign)
        assert not accepted
        assert "physically at configured H10" in reason
        assert entry["state"] == "HOLDING_AT_H10"
        assert engine.runway_manager.owner is None
    finally:
        close_engine(engine)


def test_takeoff_clearance_rejected_before_lineup_and_on_occupied_runway():
    engine = make_engine()
    try:
        entry = engine.add_manual_departure("A320", next(iter(engine.departure_routes)))
        engine._stage_next_departure()
        plane = entry["aircraft"]
        accepted, _ = engine.tower_takeoff_clearance(plane.callsign)
        assert not accepted
        plane.state = "LINE_UP"
        entry["state"] = "AWAITING_TAKEOFF_CLEARANCE"
        engine.runway_manager.acquire("ARR1", "ARRIVAL")
        accepted, _ = engine.tower_takeoff_clearance(plane.callsign)
        assert not accepted
        assert engine.runway_manager.owner == "ARR1"
    finally:
        close_engine(engine)


def test_takeoff_clearance_revalidates_changed_arrival_traffic():
    engine = make_engine()
    try:
        entry = engine.add_manual_departure("A320", next(iter(engine.departure_routes)))
        engine._stage_next_departure()
        plane = entry["aircraft"]
        plane.state = "LINE_UP"
        entry["state"] = "AWAITING_TAKEOFF_CLEARANCE"
        plane.taxi_route = [1, 2]
        plane.lat = engine.taxi_graph.nodes[2].latitude
        plane.lon = engine.taxi_graph.nodes[2].longitude
        engine._tower_takeoff_safe = lambda _aircraft: True
        other = type("Arrival", (), {"callsign": "ARR2", "phase": "FINAL",
                                      "lat": plane.lat, "lon": plane.lon,
                                      "approach_complete": True})()
        engine.manager.add(other)
        engine._tower_takeoff_safe = lambda _aircraft: not any(
            item is not plane and item.phase in {"ARRIVAL", "FINAL"}
            for item in engine.manager.all())
        accepted, _ = engine.tower_takeoff_clearance(plane.callsign)
        assert not accepted
        assert engine.runway_manager.owner is None
    finally:
        close_engine(engine)


def test_arrival_runway_ownership_is_not_released_before_configured_exit():
    engine = make_engine()
    try:
        reference = next(item for item in engine.tower_operational_graph["nodes"]
                         if item["id"] == "RWY27_23FT")
        plane = SimpleNamespace(callsign="ARR1", lat=reference["lat"],
                                lon=reference["lon"],
                                assigned_runway_exit=None, state="ROLLOUT", speed_kts=20,
                                target_heading_deg=270, target_speed_kts=20,
                                assign_heading=lambda _heading: None,
                                assign_speed=lambda _speed: None)
        assert engine.runway_manager.acquire("ARR1", "ARRIVAL")
        assert not engine._arrival_physically_clear_of_runway(plane)
        assert engine.runway_manager.owner == "ARR1"
        assert plane.assigned_runway_exit is not None
        assert plane.state == "RUNWAY_EXIT"
    finally:
        close_engine(engine)


def test_multi_aircraft_tower_page_uses_live_state_and_airport_geometry():
    from pathlib import Path
    page = (Path(__file__).resolve().parents[1] / "static" / "tower.html").read_text(encoding="utf-8")
    assert "new WebSocket" in page
    assert "next.aircraft" in page
    assert "fetch('/airport/VABB')" in page
    assert "fetch('/tower/VABB/operational-graph')" in page
    assert "'tower-graph-lines'" in page
    assert "visibility',graphVisible?'visible':'none'" in page
    assert "fetch('/airport/VABB/graph')" not in page
    assert "fitBounds" in page
    assert "markers.set(a.callsign" in page


def test_tower_graph_connectors_reuse_source_geometry_and_keep_runway_nodes_distinct():
    from pathlib import Path
    from app.simulation.tower_graph import build_tower_graph
    from app.airport.graph.builder import AirportGraphBuilder
    root = Path(__file__).resolve().parents[1]
    tower = build_tower_graph(root / "data/airports/VABB.json",
                              root / "data/semantics/VABB.json")
    airport_path = root / "data/airports/VABB.json"
    airport = __import__("json").loads(airport_path.read_text(encoding="utf-8"))
    source = AirportGraphBuilder(airport_path).build()
    ids = [node["id"] for node in tower["nodes"]]
    assert len(ids) == len(set(ids))
    assert "RWY27" in ids and "RWY27_23FT" in ids
    assert "RWY27" != "RWY27_23FT"
    nodes = {node["id"]: node for node in tower["nodes"]}
    assert (nodes["RWY27"]["lat"], nodes["RWY27"]["lon"]) == (19.0887, 72.8679)
    assert (nodes["RWY27_23FT"]["lat"], nodes["RWY27_23FT"]["lon"]) != (
        nodes["RWY27"]["lat"], nodes["RWY27"]["lon"])

    expected = {"N7": (314, 309, True), "N8": (580, 573, True),
                "N9": (363, 356, True), "N10": (0, 6, False)}
    for name, (first_id, second_id, reverse) in expected.items():
        edge = next(edge for edge in tower["edges"] if edge["id"] == f"RWY27_EXIT_TO_{name}")
        assert edge["enabled"]
        assert edge["start"] == str(first_id)
        assert edge["exit_name"] == name
        assert edge["source_nodes"] == [first_id, second_id]
        first, second = source.nodes[first_id], source.nodes[second_id]
        assert edge["source_reversed"] is reverse
        assert edge["geometry"][0] == [first.longitude, first.latitude]
        exit_node = source.nodes[edge["exit_source_node"]]
        assert edge["geometry"][-1] == [exit_node.longitude, exit_node.latitude]
        assert len(edge["geometry"]) >= 2

    centerline = [next(node for node in tower["nodes"] if node["id"] == ident)
                  for ident in tower["runway_centerline"]]
    assert tower["runway_centerline"][0] == "910"
    assert tower["runway_centerline"][-1] == "0"
    assert all(next(edge for edge in tower["edges"]
                    if edge["id"] == f"RWY27_CENTERLINE_{index}")["geometry"] ==
               [[first["lon"], first["lat"]], [second["lon"], second["lat"]]]
               for index, (first, second) in enumerate(zip(centerline, centerline[1:])))
    assert 1.0 < tower["runway_length_nm"] < 2.0
    assert next(edge for edge in tower["edges"]
                if edge["id"] == "RWY27_ARRIVAL_THRESHOLD_CONNECTOR")["enabled"]

    departure = next(edge for edge in tower["edges"] if edge["id"] == "N1_TO_910")
    assert departure["enabled"]
    assert departure["start"] == "N1" and departure["end"] == "N1_910"
    assert departure["source_nodes"] == [129, 910]
    dep_start, dep_end = source.nodes[129], source.nodes[910]
    assert departure["geometry"][-1] == [dep_end.longitude, dep_end.latitude]
    assert departure["geometry"][0] == [dep_start.longitude, dep_start.latitude]
    assert [source.nodes[129].longitude, source.nodes[129].latitude] in departure["geometry"]
    assert [source.nodes[910].longitude, source.nodes[910].latitude] in departure["geometry"]
    gap = next(edge for edge in tower["edges"] if edge["id"] == "N1_910_TO_RWY27")
    assert not gap["enabled"] and gap["geometry"] == []
    assert "No verified operational geometry" in gap["reason"]
    # The source airport object is never modified by building a Tower view.
    assert len(airport["taxiways"]) == 156
    assert all("enabled" not in taxiway for taxiway in airport["taxiways"])


def test_tower_arrival_does_not_vacate_until_assigned_exit_is_reached():
    engine = make_engine()
    try:
        reference = next(item for item in engine.tower_operational_graph["nodes"]
                         if item["id"] == "RWY27_23FT")
        plane = SimpleNamespace(callsign="ARR1", lat=reference["lat"],
                                lon=reference["lon"],
                                assigned_runway_exit=314, state="ROLLOUT", speed_kts=20,
                                target_heading_deg=270, target_speed_kts=20,
                                taxi_route=[1, 314], taxi_index=0,
                                assign_heading=lambda _heading: None,
                                assign_speed=lambda _speed: None)
        assert engine.runway_manager.acquire("ARR1", "ARRIVAL")
        assert not engine._arrival_physically_clear_of_runway(plane)
        assert plane.state == "RUNWAY_EXIT"
        assert engine.runway_manager.owner == "ARR1"
        assert not getattr(plane, "runway_vacated", False)
    finally:
        close_engine(engine)


def test_engine_loads_tower_graph_without_replacing_airport_graph():
    engine = make_engine()
    try:
        assert engine.tower_operational_graph is not None
        assert engine.tower_operational_graph is not engine.taxi_graph
        assert len(engine.tower_operational_graph["edges"]) > 6
        assert engine.runway.length_nm == pytest.approx(
            engine.tower_operational_graph["runway_length_nm"])
        assert engine.taxi_graph is not None
        assert engine.taxi_graph.nodes
        route_fix = next(point for route in engine.departure_routes.values()
                         for point in route["waypoints"] if point["name"] == "RWY27")
        assert route_fix["latitude"] == 19.0887
        assert route_fix["longitude"] == 72.8679
        assert route_fix["altitude"] == {"type": "AT_OR_ABOVE", "feet": 540}
    finally:
        close_engine(engine)


def test_tower_departure_follows_n1_129_to_910_and_stops_at_unverified_gap():
    engine = make_engine()
    try:
        connector = next(edge for edge in engine.tower_operational_graph["edges"]
                         if edge["id"] == "N1_TO_910")
        fix_edge = next(edge for edge in engine.tower_operational_graph["edges"]
                        if edge["id"] == "N1_910_TO_RWY27")
        geometry = connector["geometry"]
        plane = SimpleNamespace(
            lat=geometry[0][1], lon=geometry[0][0], state="LINE_UP_AUTHORIZED",
            phase="GROUND", on_ground=True, speed_kts=0,
            tower_departure_connector=connector, tower_departure_connector_index=0,
            assign_heading=lambda heading: setattr(plane, "target_heading_deg", heading),
            assign_speed=lambda speed: setattr(plane, "speed_kts", speed),
        )
        entry = {"state": "LINE_UP_AUTHORIZED"}

        # Movement targets each original connector vertex in order.
        engine._process_tower_departure(entry, plane, 1.0)
        assert plane.tower_departure_connector_index == 1
        assert plane.speed_kts == 8
        for index, (lon, lat) in enumerate(geometry[1:], start=1):
            plane.lat, plane.lon = lat, lon
            engine._process_tower_departure(entry, plane, 1.0)
            assert plane.tower_departure_connector_index == index + 1

        end_node = next(node for node in engine.tower_operational_graph["nodes"]
                        if node["id"] == "N1_910")
        assert (plane.lat, plane.lon) == (end_node["lat"], end_node["lon"])
        assert plane.state == "LINE_UP"
        assert plane.departure_queue_state == "AWAITING_TAKEOFF_CLEARANCE"
        assert plane.speed_kts == 0
        assert "node 910 to RWY27" in entry["last_wait_reason"]
        assert not fix_edge["enabled"]

        # The already configured departure route still begins at RWY27 and
        # carries its published lower altitude constraint; no route fix is
        # activated until a verified connector exists.
        route = next(route for route in engine.departure_routes.values()
                     if route["waypoints"][0]["name"] == "RWY27")
        fix = route["waypoints"][0]
        assert (fix["latitude"], fix["longitude"]) == (19.0887, 72.8679)
        assert fix["altitude"] == {"type": "AT_OR_ABOVE", "feet": 540}
    finally:
        close_engine(engine)


def test_tower_departure_handoff_waits_ten_seconds_after_authorized_roll():
    engine = make_engine()
    try:
        entry = engine.add_manual_departure("A320", next(iter(engine.departure_routes)))
        engine._stage_next_departure()
        plane = entry["aircraft"]
        n1_end = next(node for node in engine.tower_operational_graph["nodes"]
                      if node["id"] == "N1_910")
        plane.lat, plane.lon = n1_end["lat"], n1_end["lon"]
        plane.state = "LINE_UP"
        plane.departure_queue_state = "AWAITING_TAKEOFF_CLEARANCE"
        plane.tower_waiting_at_n1_910 = True
        entry["state"] = "AWAITING_TAKEOFF_CLEARANCE"

        accepted, _ = engine.tower_takeoff_clearance(plane.callsign)
        assert accepted
        assert getattr(plane, "tower_departure_handoff_remaining_s", None) is None
        entry["takeoff_at"] = 0
        engine._process_departure_queue(0)
        assert entry["state"] == "TAKEOFF_ROLL"
        assert plane.departure_queue_state == "TAKEOFF_ROLL"
        assert plane.tower_departure_handoff_remaining_s == 10.0
        assert engine.runway_manager.owner == plane.callsign

        route_identity = id(plane.route)
        original_position = (plane.lat, plane.lon)
        engine._advance_tower_departure_handoffs([plane], 9.5)
        engine._advance_tower_departure_handoffs([plane], 0.49)
        assert plane.tower_departure_handoff_remaining_s == pytest.approx(0.01)
        assert plane.route_index == 0
        assert plane.assigned_node != "RWY27"
        assert (plane.lat, plane.lon) == original_position

        engine._advance_tower_departure_handoffs([plane], 0.01)
        assert plane.tower_departure_handoff_remaining_s is None
        assert id(plane.route) == route_identity
        assert plane.route_index == 0
        assert plane.assigned_node == "RWY27"
        assert plane.target_node == plane.route[1]
        assert plane.state == "DEPARTURE_ROUTE_ACTIVE"
        assert (plane.lat, plane.lon) == original_position
        assert plane.target_altitude_ft >= 540
    finally:
        close_engine(engine)


def test_takeoff_clearance_accepts_line_up_authorized_aircraft_at_n1_910():
    engine = make_engine()
    try:
        entry = engine.add_manual_departure("A320", next(iter(engine.departure_routes)))
        engine._stage_next_departure()
        plane = entry["aircraft"]
        n1_end = next(node for node in engine.tower_operational_graph["nodes"]
                      if node["id"] == "N1_910")
        plane.lat, plane.lon = n1_end["lat"], n1_end["lon"]
        plane.state = "LINE_UP_AUTHORIZED"
        plane.departure_queue_state = "AWAITING_TAKEOFF_CLEARANCE"
        plane.tower_waiting_at_n1_910 = True
        entry["state"] = "AWAITING_TAKEOFF_CLEARANCE"

        accepted, reason = engine.tower_takeoff_clearance(plane.callsign)

        assert accepted, reason
        assert entry["state"] == "TAKEOFF_AUTHORIZED"
        assert plane.state == "TAKEOFF_AUTHORIZED"
        assert engine.runway_manager.owner == plane.callsign
        assert entry["takeoff_at"] == engine.TAKEOFF_CLEARANCE_DELAY_SECONDS
    finally:
        close_engine(engine)


def test_line_up_authorized_takeoff_still_requires_physical_n1_position():
    engine = make_engine()
    try:
        entry = engine.add_manual_departure("A320", next(iter(engine.departure_routes)))
        engine._stage_next_departure()
        plane = entry["aircraft"]
        plane.state = "LINE_UP_AUTHORIZED"
        plane.departure_queue_state = "AWAITING_TAKEOFF_CLEARANCE"
        plane.tower_waiting_at_n1_910 = True
        entry["state"] = "AWAITING_TAKEOFF_CLEARANCE"

        accepted, reason = engine.tower_takeoff_clearance(plane.callsign)

        assert not accepted
        assert "physically at verified N1 node 910" in reason
        assert engine.runway_manager.owner is None
        assert entry["state"] == "AWAITING_TAKEOFF_CLEARANCE"
    finally:
        close_engine(engine)


def _arrival_at_approach_fix(engine, fix_id, speed=150):
    index = next(i for i, point in enumerate(engine.approach_ai.approach_points)
                 if point["id"] == fix_id)
    point = engine.approach_ai.approach_points[index]
    arrival = SimpleNamespace(
        callsign=f"ARR-{fix_id}-{speed}", phase="FINAL", approach_index=index,
        lat=point["latitude"], lon=point["longitude"], altitude_ft=900,
        speed_kts=speed, heading_deg=270, target_node=fix_id, approach_complete=False,
        separation_status=None,
    )
    engine.manager.add(arrival)
    return arrival


def test_app03_is_a_geographic_approach_decision_point_not_runway_threshold():
    engine = make_engine()
    try:
        prediction = _arrival_at_approach_fix(engine, "APP05")
        result = arrival_app03_prediction(engine, prediction)
        assert result["status"] == "behind_app03"
        assert result["distance_to_app03_nm"] > 0
        assert result["decision_altitude_ft"] == 900
        assert result["eta_to_app03_seconds"] > 0
        # Published APP03 is several miles from the actual runway threshold.
        app03 = next(p for p in engine.approach_ai.approach_points if p["id"] == "APP03")
        assert engine.runway.distance_to_threshold(app03["latitude"], app03["longitude"]) > 2
    finally:
        close_engine(engine)


@pytest.mark.parametrize("speed", [100, 180])
def test_app03_eta_uses_live_speed(speed):
    engine = make_engine()
    try:
        arrival = _arrival_at_approach_fix(engine, "APP05", speed)
        result = arrival_app03_prediction(engine, arrival)
        assert result["eta_to_app03_seconds"] == pytest.approx(
            result["distance_to_app03_nm"] / speed * 3600, abs=0.1)
        arrival.speed_kts = speed * 2
        updated = arrival_app03_prediction(engine, arrival)
        assert updated["eta_to_app03_seconds"] == pytest.approx(
            result["eta_to_app03_seconds"] / 2, abs=0.1)
    finally:
        close_engine(engine)


def test_app03_reached_and_approach_complete_arrival_blocks_departure():
    engine = make_engine()
    try:
        entry = engine.add_manual_departure("A320", next(iter(engine.departure_routes)))
        engine._stage_next_departure()
        departure = entry["aircraft"]
        departure.state = "LINE_UP"
        departure.departure_queue_state = "AWAITING_TAKEOFF_CLEARANCE"
        entry["state"] = "AWAITING_TAKEOFF_CLEARANCE"
        arrival = _arrival_at_approach_fix(engine, "APP03")
        assert arrival_app03_prediction(engine, arrival)["status"] == "at_or_past_app03"
        assert not departure_availability(engine, departure)["available"]
    finally:
        close_engine(engine)


def test_approach_complete_arrival_blocks_departure_even_before_reservation_tick():
    engine = make_engine()
    try:
        entry = engine.add_manual_departure("A320", next(iter(engine.departure_routes)))
        engine._stage_next_departure()
        departure = entry["aircraft"]
        arrival = SimpleNamespace(
            callsign="ARR-COMPLETE", phase="APPROACH_COMPLETE", approach_complete=True,
            lat=19.0887, lon=72.8679, speed_kts=120, heading_deg=270,
            altitude_ft=0,
        )
        engine.manager.add(arrival)
        forecast = departure_availability(engine, departure)
        assert forecast["available"] is False
        assert forecast["blocking_arrivals"] == [arrival.callsign]
    finally:
        close_engine(engine)


def test_app38_arrival_is_reserved_only_when_live_eta_needs_protection():
    from app.simulation.tower_runway_prediction import arrival_reservation_required

    engine = make_engine()
    try:
        entry = engine.add_manual_departure("A320", next(iter(engine.departure_routes)))
        engine._stage_next_departure()
        arrival = _arrival_at_approach_fix(engine, "APP38", 180)
        arrival.altitude_ft = 7000
        arrival.heading_deg = 270
        assert arrival_reservation_required(engine, arrival) is False
        assert engine.runway_manager.acquire(arrival.callsign, "ARRIVAL")
        engine.runway_manager.release(arrival.callsign, engine.runway.ident)
        assert engine.runway_manager.snapshot()["state"] == "AVAILABLE"

        app03 = _arrival_at_approach_fix(engine, "APP03", 180)
        assert arrival_reservation_required(engine, app03) is True
    finally:
        close_engine(engine)


def test_arrival_reservation_releases_when_app03_eta_becomes_safe():
    engine = make_engine()
    try:
        engine.add_manual_departure("A320", next(iter(engine.departure_routes)))
        engine._stage_next_departure()
        arrival = _arrival_at_approach_fix(engine, "APP05", 120)
        arrival.heading_deg = 270
        assert engine.runway_manager.acquire(arrival.callsign, "ARRIVAL")
        assert engine.runway_manager.snapshot()["state"] == "ARRIVAL_RESERVED"

        # Moving the live aircraft farther behind APP03 clears the prediction gate.
        app38 = next(point for point in engine.approach_ai.approach_points
                     if point["id"] == "APP38")
        arrival.approach_index = engine.approach_ai.approach_points.index(app38)
        arrival.lat, arrival.lon = app38["latitude"], app38["longitude"]
        engine.update(0.1)
        assert engine.runway_manager.owner is None
    finally:
        close_engine(engine)


def test_arrival_reservation_becomes_occupied_at_runway_and_releases_at_exit():
    engine = make_engine()
    try:
        threshold = next(item for item in engine.tower_operational_graph["nodes"]
                         if item["id"] == "RWY27_23FT")
        plane = SimpleNamespace(
            callsign="ARR-VACATE", aircraft_type="A320", phase="APPROACH_COMPLETE",
            state="APPROACH_COMPLETE", lat=threshold["lat"], lon=threshold["lon"],
            speed_kts=120, altitude_ft=0, runway_vacated=False, landing_complete=False,
            assign_speed=lambda speed: setattr(plane, "speed_kts", speed),
            assign_heading=lambda heading: setattr(plane, "heading_deg", heading),
        )
        engine.manager.add(plane)
        assert engine.runway_manager.acquire(plane.callsign, "ARRIVAL")
        assert engine.runway_manager.snapshot()["state"] == "ARRIVAL_RESERVED"
        engine._advance_arrival_runway_vacate(plane, 1.0)
        assert plane.state == "RUNWAY_EXIT"
        assert engine.runway_manager.snapshot()["state"] == "ARRIVAL_RESERVED"
        for _ in range(100):
            engine._advance_arrival_runway_vacate(plane, 1.0)
            if engine.runway_manager.state == "ARRIVAL_OCCUPIED":
                break
        assert engine.runway_manager.state == "ARRIVAL_OCCUPIED"
        assert engine.runway_manager.owner == plane.callsign
        for _ in range(300):
            engine._advance_arrival_runway_vacate(plane, 1.0)
            if plane not in engine.manager.all():
                break
        assert plane.runway_vacated is True
        assert plane not in engine.manager.all()
        assert engine.runway_manager.owner is None
    finally:
        close_engine(engine)


def test_speed_radio_instructions_render_whole_knots():
    from app.intelligence.instruction_manager import format_speed_instructions

    assert format_speed_instructions("Maintain 180.6 knots") == "Maintain 181 knots"
    assert format_speed_instructions("Reduce speed to 190 knots") == "Reduce speed to 190 knots"


def test_departure_occupancy_uses_runway_length_and_takeoff_profile():
    engine = make_engine()
    try:
        entry = engine.add_manual_departure("A320", next(iter(engine.departure_routes)))
        engine._stage_next_departure()
        plane = entry["aircraft"]
        expected_speed = float(plane.departure_profile[0].get("ias_kt") or 150)
        estimate = departure_occupancy_seconds(engine, plane)
        assert estimate == pytest.approx(
            engine.tower_operational_graph["runway_length_nm"] / expected_speed * 3600
            + engine.TAKEOFF_CLEARANCE_DELAY_SECONDS,
            rel=0.01)
    finally:
        close_engine(engine)


def test_tower_ai_situation_includes_live_runway_occupancy_and_arrival_eta():
    engine = make_engine()
    try:
        entry = engine.add_manual_departure("A320", next(iter(engine.departure_routes)))
        engine._stage_next_departure()
        departure = entry["aircraft"]
        departure.state = "LINE_UP"
        departure.departure_queue_state = "AWAITING_TAKEOFF_CLEARANCE"
        entry["state"] = "AWAITING_TAKEOFF_CLEARANCE"
        arrival = _arrival_at_approach_fix(engine, "APP05", 150)
        situation = AtcOperations._situation(engine, [departure], "TOWER")
        forecast = situation["departure_runway_availability"]
        assert forecast["runway_occupancy"]["distance_nm"] == pytest.approx(
            engine.tower_operational_graph["runway_length_nm"], abs=0.0005)
        assert forecast["arrivals"][0]["callsign"] == arrival.callsign
        assert forecast["arrivals"][0]["eta_to_app03_seconds"] > 0
    finally:
        close_engine(engine)


@pytest.mark.parametrize(("speed", "expected_exit"), [(20, 6), (120, 356), (180, 69)])
def test_arrival_exit_selection_uses_runway_graph_distance_and_speed(speed, expected_exit):
    engine = make_engine()
    try:
        threshold = next(node for node in engine.tower_operational_graph["nodes"]
                         if node["id"] == "RWY27_23FT")
        aircraft = SimpleNamespace(lat=threshold["lat"], lon=threshold["lon"],
                                   speed_kts=speed, aircraft_type="A320")
        assert engine._select_tower_runway_exit(aircraft) == expected_exit
    finally:
        close_engine(engine)


def test_insufficient_predicted_separation_defers_takeoff():
    engine = make_engine()
    try:
        entry = engine.add_manual_departure("A320", next(iter(engine.departure_routes)))
        engine._stage_next_departure()
        departure = entry["aircraft"]
        arrival = _arrival_at_approach_fix(engine, "APP03")
        points = engine.approach_ai.approach_points
        # Position the arrival at APP05 on the published route and use its
        # current fast groundspeed to create an insufficient APP03 gap.
        p = points[points.index(next(p for p in points if p["id"] == "APP05"))]
        p_index = points.index(p)
        arrival.lat, arrival.lon = p["latitude"], p["longitude"]
        arrival.approach_index = p_index
        arrival.speed_kts = 180
        prediction = departure_availability(engine, departure)
        assert prediction["departure_occupancy_seconds"] < 60
        assert prediction["available"] is False
    finally:
        close_engine(engine)


def test_tower_departure_handoff_cancels_on_abort_or_removal():
    engine = make_engine()
    try:
        route = next(iter(engine.departure_routes.values()))
        for remove_aircraft in (False, True):
            plane = SimpleNamespace(
                callsign=f"DEP{int(remove_aircraft)}", phase="DEPARTURE",
                departure_queue_state="TAKEOFF_ROLL", state="TAKEOFF_ROLL",
                route=[waypoint["name"] for waypoint in route["waypoints"]],
                route_index=0, assigned_node=None, target_node=None,
                clearance=SimpleNamespace(direct_node=None),
                tower_departure_handoff_remaining_s=10.0,
                assign_altitude=lambda _altitude: None,
            )
            assert engine.runway_manager.acquire(plane.callsign, "DEPARTURE")
            engine.manager.add(plane)
            if remove_aircraft:
                engine.manager.remove(plane)
            else:
                plane.state = "TAKEOFF_ABORTED"
            engine._advance_tower_departure_handoffs([plane], 1.0)
            assert plane.tower_departure_handoff_remaining_s is None
            assert plane.assigned_node is None
            engine.runway_manager.release(plane.callsign, engine.runway.ident)
    finally:
        close_engine(engine)

