import unittest
from unittest.mock import Mock

from app.simulation.departure_queue import DepartureQueue
from app.simulation.runway_manager import RunwayManager
from app.navigation.loader import load_departure_routes
from app.simulation.engine import SimulationEngine
from app.simulation.traffic_scheduler import TrafficScheduler


class DepartureQueueTests(unittest.TestCase):
    def setUp(self):
        self.queue = DepartureQueue()
        self.route = {"route_id": "001", "name": "SID 001"}

    def test_entries_keep_fifo_order_and_ignore_duplicate_callsigns(self):
        first = self.queue.add({"callsign": "AI101", "aircraft_type": "A320"}, self.route)
        second = self.queue.add({"callsign": "AI202", "aircraft_type": "B738"}, self.route)
        duplicate = self.queue.add({"callsign": "AI101", "aircraft_type": "A320"}, self.route)

        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertIsNone(duplicate)
        self.assertEqual([item["callsign"] for item in self.queue.entries()], ["AI101", "AI202"])
        snapshot = self.queue.snapshot()
        self.assertEqual([item["position"] for item in snapshot], [1, 2])
        self.assertEqual([item["state"] for item in snapshot], ["QUEUED", "QUEUED"])

    def test_each_entry_retains_its_assigned_route_data(self):
        route = {"route_id": "001", "name": "SID 001"}
        first = self.queue.add({
            "callsign": "AI101", "aircraft_type": "A320",
            "assigned_route": {"sid_id": "001", "airway_id": "W61"},
            "flight_plan": {"waypoints": ["RWY27", "FIX1"]},
        }, route)
        second = self.queue.add({
            "callsign": "AI202", "aircraft_type": "A320",
            "assigned_route": {"sid_id": "004", "airway_id": "V1"},
        }, {"route_id": "004", "name": "SID 004"})
        self.assertEqual(first["assigned_route"]["sid_id"], "001")
        self.assertEqual(first["flight_plan"]["waypoints"], ["RWY27", "FIX1"])
        self.assertEqual(second["assigned_route"]["sid_id"], "004")

    def test_removing_head_preserves_remaining_order(self):
        for callsign in ("AI101", "AI202", "AI303"):
            self.queue.add({"callsign": callsign, "aircraft_type": "A320"}, self.route)

        self.queue.remove("AI202")

        self.assertEqual([item["callsign"] for item in self.queue.entries()], ["AI101", "AI303"])


class RunwayManagerTests(unittest.TestCase):
    def test_runway_has_one_owner_and_release_is_owner_checked(self):
        runway = RunwayManager("27")

        self.assertTrue(runway.acquire("ARR01", "ARRIVAL"))
        self.assertFalse(runway.authorize("DEP01"))
        self.assertFalse(runway.release("DEP01", "27"))
        self.assertEqual(runway.snapshot()["owner"], "ARR01")
        self.assertTrue(runway.release("ARR01", "27"))
        self.assertTrue(runway.authorize("DEP01"))
        self.assertFalse(runway.authorize("DEP02"))
        self.assertEqual(runway.snapshot()["state"], "TAKEOFF_AUTHORIZED")

    def test_arrival_reservation_is_distinct_from_physical_occupancy(self):
        runway = RunwayManager("27")
        self.assertTrue(runway.acquire("ARR01", "ARRIVAL"))
        self.assertEqual(runway.snapshot()["state"], "ARRIVAL_RESERVED")
        self.assertTrue(runway.mark_arrival_occupied("ARR01"))
        self.assertEqual(runway.snapshot()["state"], "ARRIVAL_OCCUPIED")
        self.assertTrue(runway.release("ARR01", "27"))

    def test_due_scheduled_departures_use_supplied_simulation_time_and_stable_order(self):
        scheduler = TrafficScheduler(initialize=False, database_path=":memory:")
        self.addCleanup(scheduler.db.close)
        for callsign, departure_time in (("AI202", 1100), ("AI303", 1200), ("AI101", 1100)):
            scheduler.db.upsert(callsign, "A320", "TEST", "VABB", "DXB", status="AIRPORT",
                                departure_time=departure_time)

        due = scheduler.get_due_departures(current_time=1200)

        self.assertEqual([item["callsign"] for item in due], ["AI101", "AI202", "AI303"])


class DepartureEngineTests(unittest.TestCase):
    def test_reaching_sid_end_keeps_departure_active_and_does_not_schedule_arrival(self):
        engine = SimulationEngine(session_mode="TEST", session_id="sid-end-test")
        self.addCleanup(engine.aircraft_db.close)
        self.addCleanup(engine.traffic_manager.db.close)
        self.addCleanup(engine.scheduler.db.close)
        route_id = next(iter(load_departure_routes()))
        entry = engine.add_manual_departure("A320", route_id)
        engine._process_departure_queue(1.0)
        aircraft = entry["aircraft"]
        engine.departure_queue.remove(aircraft.callsign)
        aircraft.departure_queue_state = "DEPARTED"
        aircraft.on_ground = False
        aircraft.state = "CLIMB"
        aircraft.target_node = None
        aircraft.target_speed_kts = aircraft.speed_kts
        aircraft.target_altitude_ft = aircraft.altitude_ft
        engine.scheduler.aircraft_completed = Mock()

        engine._handle_departure_route_end(aircraft)

        self.assertIn(aircraft, engine.manager.all())
        self.assertTrue(aircraft.departure_route_complete)
        engine.scheduler.aircraft_completed.assert_not_called()

    def test_h10_stage_then_tower_authorization_and_delay_before_roll(self):
        engine = SimulationEngine(session_mode="TEST", session_id="queue-test")
        self.addCleanup(engine.aircraft_db.close)
        self.addCleanup(engine.traffic_manager.db.close)
        self.addCleanup(engine.scheduler.db.close)
        route_id = next(iter(load_departure_routes()))
        engine.TAKEOFF_CLEARANCE_DELAY_SECONDS = 2.0
        entry = engine.add_manual_departure("A320", route_id)
        engine.add_manual_departure("B737", route_id)

        engine._process_departure_queue(1.0)
        aircraft = engine.manager.all()[0]
        self.assertEqual(entry["state"], "HOLDING_AT_H10")
        self.assertEqual(aircraft.state, "HOLDING_AT_H10")
        self.assertEqual(len(engine.manager.all()), 1)
        self.assertEqual(engine.departure_queue.snapshot()[1]["state"], "QUEUED")
        self.assertAlmostEqual(aircraft.lat, engine.departure_h10["lat"])
        self.assertAlmostEqual(aircraft.lon, engine.departure_h10["lon"])

        route = engine._tower_taxi_route(aircraft, "RUNWAY")
        self.assertEqual(route[0], engine.taxi_holding_points["H10"])
        self.assertEqual(route[-1], 910)
        accepted, reason = engine.tower_line_up(aircraft.callsign)
        self.assertTrue(accepted, reason)
        self.assertEqual(entry["state"], "LINE_UP_AUTHORIZED")
        self.assertIsNone(engine.runway_manager.snapshot()["owner"])
        self.assertEqual(len(engine.departure_queue.entries()), 2)

    def test_arrival_runway_owner_blocks_departure_clearance(self):
        engine = SimulationEngine(session_mode="TEST", session_id="runway-test")
        self.addCleanup(engine.aircraft_db.close)
        self.addCleanup(engine.traffic_manager.db.close)
        self.addCleanup(engine.scheduler.db.close)
        route_id = next(iter(load_departure_routes()))
        entry = engine.add_manual_departure("A320", route_id)
        engine._process_departure_queue(1.0)

        self.assertTrue(engine.runway_manager.acquire("ARR001", "ARRIVAL"))
        engine._process_departure_queue(1.0)

        self.assertEqual(entry["state"], "HOLDING_AT_H10")
        self.assertEqual(engine.runway_manager.snapshot()["owner"], "ARR001")
        self.assertEqual(engine.manager.all()[0].state, "HOLDING_AT_H10")



if __name__ == "__main__":
    unittest.main()
