import unittest
from unittest.mock import Mock, patch

from app.intelligence.aircraft_state import AircraftState
from app.navigation.loader import load_departure_routes, load_mumbai_fir_airways
from app.simulation.engine import SimulationEngine
from app.simulation.physics import move_aircraft


class DepartureAirwayTests(unittest.TestCase):
    def setUp(self):
        self.engine = SimulationEngine(session_mode="TEST", session_id="departure-airway-test")
        self.addCleanup(self.engine.aircraft_db.close)
        self.addCleanup(self.engine.traffic_manager.db.close)
        self.addCleanup(self.engine.scheduler.db.close)
        self.route = load_departure_routes()["001"]
        self.airway = self.engine.navigable_airways["W61"]
        sid_end = self.route["waypoints"][-1]
        self.aircraft = AircraftState(
            callsign="TSTDEP01", aircraft_type="A320",
            lat=sid_end["latitude"], lon=sid_end["longitude"],
            altitude_ft=5000, speed_kts=220, heading_deg=270,
            vertical_speed_fpm=1000, phase="DEPARTURE", state="CLIMB",
        )
        self.aircraft.departure_route_id = self.route["route_id"]
        self.aircraft.assigned_airway_id = "W61"
        self.aircraft.departure_waypoints = self.route["waypoints"]
        self.aircraft.departure_profile = []
        self.aircraft.on_ground = False
        self.engine.manager.add(self.aircraft)

    def test_sid_handoff_follows_ordered_airway_and_removes_at_its_endpoint(self):
        self.engine._handle_departure_route_end(self.aircraft)

        self.assertIsNone(self.aircraft.target_vertical_speed_fpm)
        self.assertGreater(self.aircraft.target_altitude_ft, 25000)
        self.assertEqual(self.aircraft.target_speed_kts, self.aircraft.cruise_tas_kts)
        expected = [point["name"] for point in self.airway["waypoints"]]
        self.assertEqual(self.aircraft.departure_airway_id, "W61")
        self.assertEqual(self.aircraft.route, expected)
        self.assertEqual(self.aircraft.route_index, 0)
        self.assertEqual(self.aircraft.assigned_node, expected[0])
        self.assertEqual(self.aircraft.target_node, expected[1])
        self.assertEqual(self.aircraft.clearance.direct_node, expected[1])
        self.assertEqual(self.aircraft.phase, "DEPARTURE")
        self.assertIn(self.aircraft, self.engine.manager.all())
        self.assertIn(expected[1], self.engine.graph.neighbors(expected[0]))

        first_target = self.engine.graph.get_node(self.aircraft.target_node)
        self.aircraft.lat, self.aircraft.lon = first_target["lat"], first_target["lon"]
        self.engine.guidance.update(self.aircraft)
        self.assertEqual(self.aircraft.assigned_node, expected[1])
        self.assertEqual(self.aircraft.target_node, expected[2])
        self.assertIn(self.aircraft, self.engine.manager.all())
        previous_position = (self.aircraft.lat, self.aircraft.lon)
        move_aircraft(self.aircraft, 1.0)
        self.assertNotEqual((self.aircraft.lat, self.aircraft.lon), previous_position)

        while self.aircraft.target_node is not None:
            target = self.engine.graph.get_node(self.aircraft.target_node)
            self.aircraft.lat, self.aircraft.lon = target["lat"], target["lon"]
            self.engine.guidance.update(self.aircraft)
        self.assertIsNone(self.aircraft.target_node)
        self.assertEqual(self.aircraft.assigned_node, expected[-1])
        self.assertIn(self.aircraft, self.engine.manager.all())

        self.engine.scheduler.aircraft_completed = Mock()
        self.engine._finish_departure_airway(self.aircraft)
        self.assertNotIn(self.aircraft, self.engine.manager.all())
        self.engine.scheduler.aircraft_completed.assert_called_once_with("TSTDEP01")

    def test_cruise_handoff_replaces_zero_vertical_rate_and_preserves_assigned_level(self):
        plane = self.aircraft
        plane.cruise_altitude_ft = 33000
        kapko = next(row for rows in self.engine.departure_profiles.values() for row in rows
                     if row["waypoint"] == "KAPKO" and row["vs_fpm"] == 0)
        for altitude, kind in ((kapko["alt_ft"], "A320"), (38000, "A359"), (35000, "UNLISTED")):
            plane.departure_route_complete = False
            plane.aircraft_type = kind
            plane.altitude_ft = altitude
            plane.target_vertical_speed_fpm = kapko["vs_fpm"]
            self.engine._handle_departure_route_end(plane)
            move_aircraft(plane, 1)
            self.assertEqual(plane.target_altitude_ft, 33000)
            self.assertLess(abs(plane.altitude_ft - 33000), abs(altitude - 33000))

    def test_missing_cruise_performance_keeps_clearance_and_completes_handoff(self):
        plane = self.aircraft
        plane.aircraft_type = "UNLISTED"
        plane.assign_altitude(25000)
        plane.assign_speed(400)
        self.engine._handle_departure_route_end(plane)
        self.assertEqual((plane.target_altitude_ft, plane.target_speed_kts), (25000, 400))
        self.assertTrue(plane.departure_route_complete)
        self.assertEqual(self.engine.departure_diagnostics[0]["status"], "cruise_profile_unavailable")

    def test_departure_progresses_from_takeoff_roll_through_sid_and_airway(self):
        entry = self.engine.add_manual_departure("A320", self.route["route_id"])
        self.engine._process_departure_queue(1.0)  # stage at H10
        aircraft = entry["aircraft"]
        accepted, reason = self.engine.tower_line_up(aircraft.callsign)
        self.assertTrue(accepted, reason)
        self.assertEqual(aircraft.departure_queue_state, "LINE_UP_AUTHORIZED")
        self.engine.departure_queue.remove(aircraft.callsign)
        aircraft.departure_queue_state = "DEPARTED"
        aircraft.on_ground = False
        aircraft.state = "CLIMB"
        aircraft.route = [point["name"] for point in self.route["waypoints"]]
        aircraft.route_index = 0
        aircraft.assigned_node = "RWY27"
        aircraft.target_node = aircraft.route[1]
        aircraft.lat = self.route["waypoints"][0]["latitude"]
        aircraft.lon = self.route["waypoints"][0]["longitude"]

        # Capture each configured SID fix, then each airway target. This tests
        # guidance and handoff state without depending on wall-clock movement.
        for waypoint in self.route["waypoints"][1:]:
            aircraft.lat, aircraft.lon = waypoint["latitude"], waypoint["longitude"]
            self.engine.update(dt=0.0)
        self.engine.update(dt=0.0)  # SID completion hands off to the airway
        self.assertIn(aircraft.departure_airway_id, self.engine.navigable_airways)
        self.assertIsNotNone(aircraft.target_node)
        while aircraft.target_node is not None:
            target = self.engine.graph.get_node(aircraft.target_node)
            aircraft.lat, aircraft.lon = target["lat"], target["lon"]
            self.engine.update(dt=0.0)
            if aircraft.target_node is not None:
                self.assertIn(aircraft, self.engine.manager.all())
                self.assertIn(aircraft.target_node, self.engine.graph.neighbors(aircraft.assigned_node))
        # The endpoint is the only point where the departure is removed.
        self.assertNotIn(aircraft, self.engine.manager.all())

    def test_missing_or_invalid_airway_keeps_aircraft_active(self):
        self.engine.navigable_airways.pop("W61")
        self.engine._handle_departure_route_end(self.aircraft)
        self.assertIn(self.aircraft, self.engine.manager.all())
        self.assertIsNone(getattr(self.aircraft, "departure_airway_id", None))

        self.aircraft.departure_route_complete = False
        self.aircraft.assigned_airway_id = "M368"
        self.engine._handle_departure_route_end(self.aircraft)
        self.assertIn(self.aircraft, self.engine.manager.all())
        self.assertIsNone(getattr(self.aircraft, "departure_airway_id", None))

    def test_only_source_ordered_airways_with_geometry_are_navigable(self):
        source = {item["airway"]: item for item in load_mumbai_fir_airways()["airways"]}
        self.assertIn("W61", self.engine.navigable_airways)
        self.assertNotIn("M368", self.engine.navigable_airways)
        self.assertFalse(source["M368"]["waypoints"])
        for airway in self.engine.navigable_airways.values():
            self.assertTrue(airway["waypoint_sequence_ordered"])
            self.assertEqual(airway["sequence_status"], "ordered_in_source")

    def test_scheduled_assignment_uses_an_ordered_airway_sharing_the_sid_exit(self):
        airway_id = self.engine._departure_airway_for(self.route, "LHR")
        self.assertIn(airway_id, self.engine.navigable_airways)
        airway = self.engine.navigable_airways[airway_id]
        self.assertTrue(any(point["name"] == self.route["waypoints"][-1]["name"]
                            for point in airway["waypoints"]))
        self.assertGreaterEqual(len(airway["waypoints"]), 2)

    def test_sid_end_keeps_departure_phase_and_does_not_run_approach_ai(self):
        names = [point["name"] for point in self.route["waypoints"]]
        self.aircraft.assign_route(names)
        self.aircraft.route_index = len(names) - 2
        self.aircraft.assigned_node = names[-2]
        self.aircraft.target_node = names[-1]
        self.aircraft.clearance.direct_node = names[-1]
        self.aircraft.lat = self.route["waypoints"][-1]["latitude"]
        self.aircraft.lon = self.route["waypoints"][-1]["longitude"]

        self.engine.guidance.update(self.aircraft)
        self.assertIsNone(self.aircraft.target_node)
        self.assertEqual(self.aircraft.phase, "DEPARTURE")

        self.engine._handle_departure_route_end(self.aircraft)
        self.assertEqual(self.aircraft.phase, "DEPARTURE")
        self.assertEqual(self.aircraft.target_node, self.airway["waypoints"][1]["name"])

        with patch.object(self.engine.approach_ai, "update") as approach_update:
            self.engine.update(dt=0.0)
        approach_update.assert_not_called()

    def test_airway_choice_follows_eastbound_sid_track(self):
        airway = self.engine.navigable_airways["V1"]
        bimot, sakun = airway["waypoints"][1:3]
        eastbound_route = {"route_id": "eastbound-test", "waypoints": [
            {"name": bimot["name"], "latitude": bimot["lat"], "longitude": bimot["lon"]},
            {"name": sakun["name"], "latitude": sakun["lat"], "longitude": sakun["lon"]},
        ]}
        selected = self.engine._departure_airway_for(eastbound_route, "ZRH")
        self.assertIn(selected, {"V1", "V2"})
        selected_airway = self.engine.navigable_airways[selected]
        index = next(i for i, point in enumerate(selected_airway["waypoints"])
                     if point["name"] == "SAKUN")
        self.assertEqual(selected_airway["waypoints"][index + 1]["name"], "BBB")

    def test_sakun_uses_reverse_airway_order_for_westbound_sid_track(self):
        route = load_departure_routes()["004"]
        selected = self.engine._departure_airway_for(route, "ZRH")
        self.assertIn(selected, self.engine.navigable_airways)
        sequence = self.engine._departure_airway_sequence(
            route, self.engine.navigable_airways[selected]
        )
        self.assertEqual(sequence[0]["name"], "SAKUN")
        self.assertNotEqual(sequence[1]["name"], "BBB")

    def test_sakun_profile_and_first_airway_leg(self):
        from app.navigation.departure_profile import match_departure_profile
        route = self.engine.departure_routes["004"]
        plane = self.aircraft
        plane.departure_route_id = "004"
        plane.departure_waypoints = route["waypoints"]
        plane.departure_profile = match_departure_profile(route, "A320", self.engine.departure_profiles)
        plane.assign_route([point["name"] for point in route["waypoints"]])
        plane.route_index = 2
        plane.assigned_node = "NM562"
        plane.target_node = "SAKUN"
        plane.clearance.direct_node = "SAKUN"
        plane.assigned_airway_id = self.engine._departure_airway_for(route, "ZRH")
        plane.lat, plane.lon = 19.220231, 72.456808
        plane.altitude_ft = 9000
        plane.speed_kts = 284
        plane.cruise_altitude_ft = float("nan")
        self.engine.update(dt=1)
        self.assertEqual(plane.target_altitude_ft, 28000)
        self.assertAlmostEqual(plane.target_vertical_speed_fpm, 19000 * 284 / (75.1 * 60), delta=3)
        self.assertTrue(9000 < plane.altitude_ft < 9050)
        plane.departure_profile = None
        self.engine.update(dt=0)
        self.assertEqual(plane.target_altitude_ft, 28000)
        plane.lat, plane.lon = 19.607483, 71.196914
        self.engine.update(dt=0)
        self.assertEqual(plane.assigned_node, "SAKUN")
        self.assertEqual(plane.departure_intercept_fix, plane.target_node)
        self.assertGreater(plane.target_altitude_ft, 28000)
        fix = self.engine.graph.get_node(plane.target_node)
        plane.lat, plane.lon = fix["lat"], fix["lon"]
        self.engine.update(dt=0)
        self.assertIsNone(plane.departure_intercept_fix)

    def test_hold_and_final_own_sakun_altitude(self):
        plane = self.aircraft
        plane.departure_route_id = "004"
        plane.departure_waypoints = self.engine.departure_routes["004"]["waypoints"]
        plane.target_node = "SAKUN"
        for phase, state, managed in (("DEPARTURE", "HOLDING", False),
                                      ("DEPARTURE", "CLIMB", True),
                                      ("FINAL", "APPROACH", False)):
            with self.subTest(phase=phase, state=state, managed=managed):
                plane.phase, plane.state = phase, state
                plane.assign_altitude(8000)
                with (patch.object(self.engine.guidance, "update"),
                      patch.object(self.engine.arrival_ai, "update"),
                      patch.object(self.engine.approach_ai, "update"),
                      patch.object(self.engine.holding_manager, "has_active_holding_route",
                                   return_value=managed)):
                    self.engine.update(dt=0)
                self.assertEqual(plane.target_altitude_ft, 8000)

    def test_reverse_order_handoff_preserves_departure_state_and_heading(self):
        route = load_departure_routes()["004"]
        self.aircraft.departure_route_id = route["route_id"]
        self.aircraft.departure_waypoints = route["waypoints"]
        self.aircraft.assigned_airway_id = self.engine._departure_airway_for(route, "ZRH")
        self.aircraft.route = [point["name"] for point in route["waypoints"]]
        self.aircraft.assigned_node = "SAKUN"
        self.aircraft.target_node = None

        self.engine._handle_departure_route_end(self.aircraft)

        airway = self.engine.navigable_airways[self.aircraft.departure_airway_id]
        sequence = self.engine._departure_airway_sequence(route, airway)
        self.assertEqual(self.aircraft.route,
                         [point["name"] for point in route["waypoints"]]
                         + [point["name"] for point in sequence[1:]])
        self.assertEqual(self.aircraft.target_node, sequence[1]["name"])
        self.assertEqual(self.aircraft.phase, "DEPARTURE")
        self.assertEqual(self.aircraft.controller, "Departure")
        expected_heading = self.engine.guidance.navigator.heading_to_node(
            self.aircraft, self.aircraft.target_node
        )
        self.assertAlmostEqual(self.aircraft.target_heading_deg, expected_heading)
        self.assertEqual(self.aircraft.departure_airway_endpoint, sequence[-1]["name"])

        self.engine.scheduler.aircraft_completed = Mock()
        self.aircraft.assigned_node = sequence[-1]["name"]
        self.aircraft.target_node = None
        self.engine._finish_departure_airway(self.aircraft)
        self.assertNotIn(self.aircraft, self.engine.manager.all())
        self.engine.scheduler.aircraft_completed.assert_called_once_with("TSTDEP01")

    def test_assigned_long_route_preserves_all_airway_fixes_and_cursor(self):
        route = self.engine.departure_routes["001"]
        airway = self.engine.navigable_airways["W61"]
        sequence = self.engine._departure_airway_sequence(route, airway)
        self.assertGreaterEqual(len(sequence), 3)
        expected_sid = [point["name"] for point in route["waypoints"]]
        expected_airway = [point["name"] for point in sequence[1:]]
        self.aircraft.departure_route_id = route["route_id"]
        self.aircraft.assigned_airway_id = "W61"
        self.aircraft.route = expected_sid + expected_airway
        self.aircraft.route_index = len(expected_sid) - 1
        self.aircraft.assigned_node = expected_sid[-1]
        self.aircraft.target_node = expected_airway[0]

        self.engine._handle_departure_route_end(self.aircraft)

        self.assertEqual(self.aircraft.route, expected_sid + expected_airway)
        self.assertEqual(self.aircraft.route_index, len(expected_sid) - 1)
        self.assertEqual(self.aircraft.target_node, expected_airway[0])
        for index, name in enumerate(expected_airway):
            node = self.engine.graph.get_node(name)
            self.aircraft.lat, self.aircraft.lon = node["lat"], node["lon"]
            self.engine.guidance.update(self.aircraft)
            if index + 1 < len(expected_airway):
                self.assertEqual(self.aircraft.assigned_node, name)
                self.assertEqual(self.aircraft.target_node, expected_airway[index + 1])

    def test_scheduled_aircraft_keep_individually_assigned_sids(self):
        engine = self.engine
        route_a = engine.departure_routes["001"]
        route_b = engine.departure_routes["004"]
        self.assertNotEqual(len(route_a["waypoints"]), len(route_b["waypoints"]))
        self.assertIs(engine._departure_route_for(
            "DXB", assigned_route={"sid_id": "001"}), route_a)
        self.assertIs(engine._departure_route_for(
            "DXB", assigned_route={"sid_id": "004"}), route_b)

    def test_invalid_assigned_airway_is_reported_without_route_substitution(self):
        self.aircraft.assigned_airway_id = "M368"
        before = list(self.aircraft.route)
        self.engine._handle_departure_route_end(self.aircraft)
        self.assertEqual(self.engine.departure_diagnostics[0]["status"],
                         "invalid_assigned_airway")
        self.assertEqual(self.aircraft.route, before)

    def test_unknown_waypoint_in_assigned_plan_is_rejected_at_staging(self):
        entry = self.engine.add_manual_departure("A320", self.route["route_id"])
        entry["flight_plan_waypoints"] = [
            point["name"] for point in self.route["waypoints"]
        ] + ["MISSING-FIX"]
        self.engine._process_departure_queue(1.0)
        self.assertIsNone(entry["aircraft"])
        self.assertEqual(self.engine.departure_diagnostics[0]["status"],
                         "missing_departure_waypoint")

    def test_disconnected_assigned_airway_tail_is_not_substituted(self):
        entry = self.engine.add_manual_departure("A320", self.route["route_id"])
        entry["airway_id"] = "W61"
        entry["flight_plan_waypoints"] = [
            point["name"] for point in self.route["waypoints"]
        ] + ["BETKU", "LIGPI"]
        self.engine._process_departure_queue(1.0)
        aircraft = entry["aircraft"]
        self.assertEqual(aircraft.route[-2:], ["BETKU", "LIGPI"])
        aircraft.assigned_node = self.route["waypoints"][-1]["name"]
        aircraft.target_node = None

        self.engine._handle_departure_route_end(aircraft)

        self.assertEqual(self.engine.departure_diagnostics[0]["status"],
                         "invalid_airway_sequence")
        self.assertIsNone(getattr(aircraft, "departure_airway_id", None))

    def test_all_sids_with_usable_airway_continue_in_track_compatible_direction(self):
        for route in load_departure_routes().values():
            selected = self.engine._departure_airway_for(route, "ZRH")
            if selected is None:
                continue
            sequence = self.engine._departure_airway_sequence(
                route, self.engine.navigable_airways[selected]
            )
            self.assertIsNotNone(sequence, route["route_id"])
            self.assertEqual(
                sequence[0]["name"], route["waypoints"][-1]["name"],
                route["route_id"],
            )
            self.assertGreaterEqual(len(sequence), 2, route["route_id"])

    def test_unavailable_airway_dataset_does_not_block_engine_startup(self):
        with patch("app.simulation.engine.load_mumbai_fir_airways",
                   side_effect=ValueError("invalid airway JSON")):
            engine = SimulationEngine(session_mode="TEST", session_id="missing-airway-data")
        self.addCleanup(engine.aircraft_db.close)
        self.addCleanup(engine.traffic_manager.db.close)
        self.addCleanup(engine.scheduler.db.close)
        self.assertEqual(engine.navigable_airways, {})
        self.assertEqual(engine.mumbai_fir_airways["airways"], [])


if __name__ == "__main__":
    unittest.main()
