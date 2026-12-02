import unittest
from types import SimpleNamespace

from app.simulation.engine import SimulationEngine
from app.simulation.world import SimulationWorld


class CruiseAirwaySpawningTests(unittest.TestCase):
    EXPECTED_SPAWN_FIXES = {
        "V1": "KARKU",
        "W14": "TAXUN",
        "G450": "ORLID",
        "A474": "MURUS",
        "B459": "CLAVA",
        "P751": "ANGAL",
        "N571": "DOGET",
    }

    def setUp(self):
        self.engine = SimulationEngine(session_mode="TEST", session_id="cruise-airway-test")
        self.addCleanup(self.engine.aircraft_db.close)
        self.addCleanup(self.engine.traffic_manager.db.close)
        self.addCleanup(self.engine.scheduler.db.close)

    def test_cruise_airways_use_verified_geographic_terminal_endpoints(self):
        self.assertEqual(set(self.engine.CRUISE_SPAWN_AIRWAYS), set(self.EXPECTED_SPAWN_FIXES))
        for airway_id, expected_fix in self.EXPECTED_SPAWN_FIXES.items():
            with self.subTest(airway=airway_id):
                plan = self.engine._cruise_route_for_airway(airway_id)
                self.assertIsNotNone(plan)
                self.assertEqual(plan["route"][0], expected_fix)
                self.assertTrue(all(
                    second in self.engine.graph.neighbors(first)
                    for first, second in zip(plan["route"], plan["route"][1:])
                ))

    def test_n571_inbound_route_transitions_to_v2_in_verified_order(self):
        aircraft = self.engine.spawn_cruising_aircraft("N571")
        self.assertEqual((aircraft.phase, aircraft.lat, aircraft.lon),
                         ("CRUISE", 21.1175, 66.0003))
        self.assertEqual(aircraft.route,
                         ["DOGET", "SUGID", "BIMOT", "SAKUN", "BBB"])
        self.assertEqual(aircraft.cruise_route_airways, ["N571", "V2"])
        self.assertEqual(aircraft.target_node, "SUGID")

        for target in aircraft.route[1:]:
            node = self.engine.graph.get_node(target)
            aircraft.lat, aircraft.lon = node["lat"], node["lon"]
            self.engine._advance_cruise_aircraft(aircraft)
            if target == "SUGID":
                self.assertEqual(aircraft.active_airway_id, "V2")
                self.assertEqual(aircraft.target_node, "BIMOT")

        self.assertTrue(aircraft.cruise_route_complete)
        self.assertNotIn(aircraft, self.engine.manager.all())
        self.assertEqual(aircraft.assigned_node, "BBB")

    def test_ordered_standalone_airway_can_spawn_from_either_end(self):
        points = self.engine.navigable_airways["W14"]["waypoints"]
        for direction, expected, end in (("forward", points[0]["name"], points[-1]["name"]),
                                         ("reverse", points[-1]["name"], points[0]["name"])):
            with self.subTest(direction=direction):
                plan = self.engine._cruise_route_for_airway("W14", direction,
                                                            continue_connected=False)
                self.assertEqual(plan["route"][0], expected)
                self.assertEqual(plan["route"][-1], end)
                self.assertTrue(all(second in self.engine.graph.neighbors(first)
                                    for first, second in zip(plan["route"], plan["route"][1:])))
                aircraft = self.engine.spawn_cruising_aircraft(
                    "W14", direction=direction, continue_connected=False
                )
                self.assertEqual(aircraft.assigned_node, expected)
                self.assertIn(aircraft, self.engine.manager.all())

    def test_v1_to_g450_connected_route_tracks_the_verified_join_both_ways(self):
        forward = self.engine._cruise_route_for_airway(
            "V1", "forward", continuation_airways=["G450"]
        )
        self.assertEqual(forward["transitions"].get("BBB"), "G450")
        self.assertEqual(forward["airway_ids"], ["V1", "G450"])
        join_index = forward["route"].index("BBB")
        self.assertEqual(forward["route"][join_index - 1], "SAKUN")
        self.assertEqual(forward["route"][join_index + 1], "OPAKA")

        westbound = self.engine._cruise_route_for_airway(
            "G450", "forward", continuation_airways=["V1"]
        )
        self.assertEqual(westbound["transitions"].get("BBB"), "V1")
        self.assertEqual(westbound["airway_ids"], ["G450", "V1"])
        reverse_join_index = westbound["route"].index("BBB")
        self.assertEqual(westbound["route"][reverse_join_index + 1], "SAKUN")

        aircraft = self.engine.spawn_cruising_aircraft(
            "V1", direction="forward", continuation_airways=["G450"]
        )
        for target in aircraft.route[1:join_index + 1]:
            node = self.engine.graph.get_node(target)
            aircraft.lat, aircraft.lon = node["lat"], node["lon"]
            self.engine._advance_cruise_aircraft(aircraft)
        self.assertIn(aircraft, self.engine.manager.all())
        self.assertEqual(aircraft.assigned_node, "BBB")
        self.assertEqual(aircraft.active_airway_id, "G450")
        self.assertIsNotNone(aircraft.target_node)
        self.assertIn(aircraft.target_node, self.engine.graph.neighbors("BBB"))

        reverse_aircraft = self.engine.spawn_cruising_aircraft(
            "G450", direction="forward", continuation_airways=["V1"]
        )
        reverse_join_index = reverse_aircraft.route.index("BBB")
        for target in reverse_aircraft.route[1:reverse_join_index + 1]:
            node = self.engine.graph.get_node(target)
            reverse_aircraft.lat, reverse_aircraft.lon = node["lat"], node["lon"]
            self.engine._advance_cruise_aircraft(reverse_aircraft)
        self.assertIn(reverse_aircraft, self.engine.manager.all())
        self.assertEqual(reverse_aircraft.active_airway_id, "V1")
        self.assertEqual(reverse_aircraft.target_node, "SAKUN")
        self.assertIn(reverse_aircraft.target_node, self.engine.graph.neighbors("BBB"))

    def test_ordered_w14_chain_flies_through_both_shared_fixes(self):
        from app.simulation.physics import move_aircraft
        aircraft = self.engine.spawn_cruising_aircraft("W14", direction="reverse",
                                                      continuation_airways=["L505", "G450"])
        self.assertEqual(aircraft.airway_transitions, {"EXOLU": "L505", "OPAKA": "G450"})
        seen = set()
        for _ in range(16000):
            self.engine._advance_cruise_aircraft(aircraft)
            seen.add(aircraft.active_airway_id)
            if getattr(aircraft, "cruise_route_complete", False):
                break
            move_aircraft(aircraft, 1)
        self.assertEqual(seen, {"W14", "L505", "G450"})
        self.assertTrue(aircraft.cruise_route_complete)
        self.assertEqual(aircraft.assigned_node, "TAMID")
        self.assertIsNone(self.engine._cruise_route_for_airway("W14", "reverse",
                          continuation_airways=["L505", "W14"]))
        self.assertIsNone(self.engine._cruise_route_for_airway("W14", "forward",
                          continuation_airways=["L505"]))

    def test_normal_scheduler_visits_both_configured_ends(self):
        self.engine.session_mode = "NORMAL"
        self.engine.traffic_manager = SimpleNamespace(active_wave_capacity=1, MAX_ACTIVE_AIRCRAFT=1)
        starts = {}
        for _ in range(2 * len(self.engine.CRUISE_SPAWN_AIRWAYS)):
            self.engine._process_cruise_spawns(60)
            aircraft, = self.engine.manager.all()
            starts.setdefault(aircraft.active_airway_id, set()).add(aircraft.assigned_node)
            self.engine.manager.remove(aircraft)
        for ident in self.engine.CRUISE_SPAWN_AIRWAYS:
            points = self.engine.navigable_airways[ident]["waypoints"]
            self.assertEqual(starts[ident], {points[0]["name"], points[-1]["name"]})

    def test_cruise_flight_level_parity_uses_actual_direction(self):
        performance = {"cruise_altitude_ft": 35000, "max_cruise_altitude_ft": 39000}
        self.assertEqual(self.engine._cruise_flight_level(performance, 90) % 2000, 1000)
        self.assertEqual(self.engine._cruise_flight_level(performance, 270) % 2000, 0)

    def test_a320_and_b737_spawn_at_type_specific_cruise_and_persist(self):
        spawned = [
            self.engine.spawn_cruising_aircraft("V1", "A320"),
            self.engine.spawn_cruising_aircraft("W14", "B737"),
        ]
        world = SimulationWorld.__new__(SimulationWorld)
        world.engine = self.engine
        world.airport = "VABB"
        world.session_mode = "TEST"
        world.session_id = "cruise-airway-test"
        world._normal_engine = None

        initial_profiles = []
        for aircraft in spawned:
            with self.subTest(type=aircraft.aircraft_type):
                self.assertGreaterEqual(aircraft.altitude_ft, 30000)
                self.assertLessEqual(aircraft.altitude_ft, 39000)
                self.assertEqual(aircraft.altitude_ft, aircraft.target_altitude_ft)
                self.assertEqual(aircraft.speed_kts, aircraft.target_speed_kts)
                self.assertGreater(aircraft.speed_kts, 400)
                self.assertAlmostEqual(aircraft.speed_kts, aircraft.cruise_tas_kts)
                initial_profiles.append((aircraft.altitude_ft, aircraft.speed_kts))
        self.engine.update(1.0)
        for aircraft in spawned:
            with self.subTest(type=aircraft.aircraft_type, update="engine"):
                self.assertEqual(aircraft.altitude_ft, aircraft.target_altitude_ft)
                self.assertEqual(aircraft.speed_kts, aircraft.target_speed_kts)

        self.assertNotEqual(initial_profiles[0], initial_profiles[1])
        state = world.get_state()
        state_by_callsign = {item["callsign"]: item for item in state["aircraft"]}
        for aircraft in spawned:
            item = state_by_callsign[aircraft.callsign]
            self.assertEqual(item["altitude"], aircraft.altitude_ft)
            self.assertEqual(item["speed"], aircraft.speed_kts)
            self.assertEqual(item["cruise_tas_kts"], aircraft.cruise_tas_kts)
            self.assertEqual(item["cruise_ias_kts"], aircraft.cruise_ias_kts)

    def test_cruise_spawn_rejects_aircraft_without_performance_data(self):
        with self.assertRaisesRegex(ValueError, "Cruise performance is unavailable"):
            self.engine.spawn_cruising_aircraft("V1", "UNKNOWN")
        self.assertEqual(self.engine.manager.all(), [])

    def test_unverified_and_excluded_airways_cannot_be_spawn_locations(self):
        self.assertNotIn("M368", self.engine.navigable_airways)
        for airway_id in ("M368", "V2", "W28", "Q29"):
            with self.subTest(airway=airway_id):
                with self.assertRaises(ValueError):
                    self.engine.spawn_cruising_aircraft(airway_id)

    def test_missing_route_geometry_fails_without_adding_aircraft(self):
        self.engine.navigable_airways.pop("V1")
        before = len(self.engine.manager.all())
        with self.assertRaises(ValueError):
            self.engine.spawn_cruising_aircraft("V1")
        self.assertEqual(len(self.engine.manager.all()), before)

    def test_normal_cruise_spawner_releases_airways_in_order_with_capacity_limit(self):
        self.engine.session_mode = "NORMAL"
        self.engine.traffic_manager = SimpleNamespace(
            active_wave_capacity=2, MAX_ACTIVE_AIRCRAFT=2,
        )

        self.engine._process_cruise_spawns(60)
        self.engine._process_cruise_spawns(60)
        self.engine._process_cruise_spawns(60)

        aircraft = self.engine.manager.all()
        self.assertEqual(len(aircraft), 2)
        self.assertEqual([item.active_airway_id for item in aircraft], ["V1", "W14"])
        self.assertTrue(all(item.phase == "CRUISE" for item in aircraft))


if __name__ == "__main__":
    unittest.main()
