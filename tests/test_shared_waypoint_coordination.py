import unittest
from types import SimpleNamespace

from app.simulation.engine import SimulationEngine


class FakeGraph:
    def __init__(self):
        self.nodes = {"AKTOD": {"lat": 19.0, "lon": 73.0}}

    def get_node(self, name):
        return self.nodes[str(name).upper()]


class FakeHoldingManager:
    def __init__(self, held, state):
        self.held = held
        self.state = state
        self.pattern = {"id": "AKTOD_HOLD", "trigger_waypoint": "AKTOD"}

    def has_active_holding_route(self, aircraft):
        return aircraft is self.held

    def state_for(self, aircraft):
        return self.state if aircraft is self.held else None

    def _holding_route_by_id(self, _route_id):
        return self.pattern

    def racetrack_waypoints(self, _pattern):
        return [{"latitude": 19.0, "longitude": 73.0},
                {"latitude": 19.05, "longitude": 73.05}]

    @staticmethod
    def _distance_nm(_first, _second):
        return 1.6667


class SharedWaypointCoordinationTests(unittest.TestCase):
    def setup_conflict(self, *, crossing_lat=19.05, crossing_alt=18000,
                       crossing_rate=0, held_level=18000, hold_eta=60,
                       crossing_speed=200):
        held = SimpleNamespace(
            callsign="A", route=["AKTOD", "FIXA"], route_index=0,
            phase="ARRIVAL", lat=19.0, lon=73.0, altitude_ft=held_level,
            vertical_speed_fpm=0, speed_kts=200, holding_speed_kts=200,
            holding_altitude_ft=held_level, target_speed_kts=200,
            target_altitude_ft=held_level, target_vertical_speed_fpm=0,
            arrival_route_id="RA", target_node="AKTOD", crossing_clearance=None,
        )
        crossing = SimpleNamespace(
            callsign="B", route=["ENTRY", "AKTOD", "FIXB"], route_index=0,
            phase="ARRIVAL", lat=crossing_lat, lon=73.0,
            altitude_ft=crossing_alt, vertical_speed_fpm=crossing_rate,
            target_vertical_speed_fpm=crossing_rate, speed_kts=crossing_speed,
            target_speed_kts=crossing_speed, target_altitude_ft=crossing_alt,
            arrival_route_id="RB", target_node="AKTOD",
            crossing_clearance={"fix": "AKTOD", "altitude_ft": crossing_alt,
                                "distance_nm": crossing_speed / 60},
            current_distance=crossing_speed / 60,
        )
        state = {"holding_route_id": "AKTOD_HOLD", "rejoin_waypoint": "AKTOD",
                 "target_holding_level_ft": held_level, "holding_rejoin_index": 0,
                 "holding_waypoints": [], "seconds_to_rejoin": hold_eta}
        engine = object.__new__(SimulationEngine)
        engine.holding_manager = FakeHoldingManager(held, state)
        engine.holding_routes = [engine.holding_manager.pattern]
        engine.arrival_routes = {}
        engine.graph = FakeGraph()
        engine.MIN_MERGE_SEPARATION_NM = 6.0
        engine.MIN_VERTICAL_SEPARATION_FT = 1000
        engine.SEQUENCING_DECISION_HORIZON_SECONDS = 1800
        return engine, held, crossing

    def test_aktod_same_level_simultaneous_hold_and_crossing_conflict(self):
        engine, held, crossing = self.setup_conflict(crossing_lat=19.0, hold_eta=0)
        conflicts = engine._detect_held_waypoint_conflicts([held, crossing])
        self.assertEqual(len(conflicts), 1)
        conflict = conflicts[0]
        self.assertEqual(conflict["waypoint"], "AKTOD")
        self.assertEqual(conflict["conflict_type"], "ACTIVE_HOLD_CROSSING")
        self.assertEqual(conflict["priority_callsign"], "A")
        self.assertEqual(conflict["trailing_callsign"], "B")
        self.assertEqual(conflict["predicted_timing"]["predicted_levels_ft"], {"A": 18000, "B": 18000})

    def test_different_safe_flight_levels_do_not_trigger_conflict(self):
        engine, held, crossing = self.setup_conflict(
            crossing_lat=19.0, hold_eta=0, crossing_alt=16000, held_level=18000,
        )
        self.assertEqual(engine._detect_held_waypoint_conflicts([held, crossing]), [])

    def test_climbing_aircraft_is_assessed_at_predicted_waypoint_altitude(self):
        engine, held, crossing = self.setup_conflict(
            crossing_lat=19.0, hold_eta=60, crossing_alt=16000, held_level=18000,
            crossing_rate=2000,
        )
        conflict, = engine._detect_held_waypoint_conflicts([held, crossing])
        self.assertEqual(conflict["predicted_timing"]["predicted_levels_ft"]["B"], 18000)
        self.assertEqual(conflict["predicted_timing"]["predicted_vertical_separation_ft"], 0)

    def test_descending_aircraft_is_assessed_at_predicted_waypoint_altitude(self):
        engine, held, crossing = self.setup_conflict(
            crossing_lat=19.0, hold_eta=60, crossing_alt=20000, held_level=18000,
            crossing_rate=-2000,
        )
        conflict, = engine._detect_held_waypoint_conflicts([held, crossing])
        self.assertEqual(conflict["predicted_timing"]["predicted_levels_ft"]["B"], 18000)

    def test_eta_changes_remove_stale_conflict(self):
        engine, held, crossing = self.setup_conflict(crossing_lat=19.0, hold_eta=0)
        self.assertEqual(len(engine._detect_held_waypoint_conflicts([held, crossing])), 1)
        crossing.lat = 20.0
        crossing.crossing_clearance["distance_nm"] = 100
        self.assertEqual(engine._detect_held_waypoint_conflicts([held, crossing]), [])

    def test_aircraft_already_incompatible_at_waypoint_is_flagged(self):
        engine, held, crossing = self.setup_conflict(crossing_lat=19.0, hold_eta=0)
        crossing.target_vertical_speed_fpm = 0
        crossing.altitude_ft = 18000
        conflict, = engine._detect_held_waypoint_conflicts([held, crossing])
        self.assertIn("holding_circuit_seconds", conflict["predicted_timing"])
        self.assertIn("rejected_alternatives", conflict["predicted_timing"])


if __name__ == "__main__":
    unittest.main()
