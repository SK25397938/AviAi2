import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.intelligence.instruction_manager import InstructionManager
from app.simulation.atc_communication import AtcCommunication, FREQUENCIES


class CommunicationTests(unittest.TestCase):
    def test_radio_speed_rounding_matches_readback_validation(self):
        from app.intelligence.instruction_manager import format_speed_instructions

        instruction = format_speed_instructions("Maintain 180.6 knots")
        self.assertEqual(instruction, "Maintain 181 knots")
        self.assertEqual(AtcCommunication.validate_readback(
            "AIC123", "AIC123 maintain 181 knots", {"speed_kts": 180.6}), "VALIDATED")

    def setUp(self):
        self.store = AtcCommunication()
        self.connection = sqlite3.connect(":memory:")
        self.engine = SimpleNamespace(
            scheduler=SimpleNamespace(db=SimpleNamespace(conn=self.connection)),
            manager=SimpleNamespace(all=lambda: self.aircraft),
            instructions=InstructionManager(),
        )
        self.store.bind_engine(self.engine)
        self.engine.instructions.communication_callback = self.store.on_instruction
        self.aircraft = [
            self.aircraft_state("ARR1", "ARRIVAL"),
            self.aircraft_state("DEP1", "DEPARTURE", "TAKEOFF_AUTHORIZED"),
            self.aircraft_state("TWR1", "FINAL"),
        ]

    def tearDown(self):
        self.connection.close()

    @staticmethod
    def aircraft_state(callsign, phase, departure_state=None):
        return SimpleNamespace(
            callsign=callsign, aircraft_type="A320", phase=phase, state="ENROUTE",
            departure_queue_state=departure_state, target_node="FIX1", controller=None,
            last_instruction=None,
        )

    def test_three_frequencies_and_state_assignment(self):
        snapshot = self.store.snapshot(self.engine)
        self.assertEqual(tuple(snapshot["channels"]), FREQUENCIES)
        self.assertEqual(
            {item.callsign: item.communication_frequency for item in self.aircraft},
            {"ARR1": "ARRIVAL", "DEP1": "TOWER", "TWR1": "TOWER"},
        )
        self.assertEqual(snapshot["channels"]["TOWER"]["aircraft_count"], 2)

    def test_handoff_is_recorded_on_old_and_new_frequency_once(self):
        aircraft = self.aircraft[0]
        self.store.sync_aircraft(self.engine)
        aircraft.phase = "FINAL"
        self.store.sync_aircraft(self.engine)
        self.store.sync_aircraft(self.engine)
        snapshot = self.store.snapshot(self.engine)
        old = snapshot["channels"]["ARRIVAL"]["messages"]
        new = snapshot["channels"]["TOWER"]["messages"]
        self.assertEqual(len([m for m in old if m["message_type"] == "FREQUENCY_HANDOFF"]), 1)
        self.assertEqual(len([m for m in new if m["message_type"] == "FREQUENCY_HANDOFF"]), 1)
        self.assertEqual(aircraft.communication_frequency, "TOWER")

    def test_atc_command_and_pilot_readback_are_separate_and_ack_is_audited(self):
        aircraft = self.aircraft[0]
        self.store.sync_aircraft(self.engine)
        record = self.engine.instructions.issue(
            aircraft, "Combined ATC", "ARR1 descend to 5000 feet",
            parameters={"altitude_ft": 5000},
        )
        command_id = record["command_id"]
        self.store.record_readback(command_id, "ARR1", "Descending to 5000, ARR1", True)
        snapshot = self.store.snapshot(self.engine)
        self.assertEqual(len(snapshot["commands"]), 1)
        self.assertEqual(snapshot["commands"][0]["command_id"], command_id)
        messages = snapshot["channels"]["ARRIVAL"]["messages"]
        self.assertEqual([m["speaker_type"] for m in messages], ["ATC", "PILOT"])
        self.assertEqual(snapshot["commands"][0]["acknowledged"], False)

        updated = self.store.acknowledge(command_id, True, "operator-event-1")
        self.assertTrue(updated["acknowledged"])
        self.assertEqual(updated["acknowledgement_source"], "OPERATOR")
        self.assertEqual(self.connection.execute(
            "SELECT COUNT(*) FROM atc_radio_acknowledgements"
        ).fetchone()[0], 1)

    def test_incorrect_readback_does_not_acknowledge_and_execution_is_independent(self):
        aircraft = self.aircraft[0]
        self.store.sync_aircraft(self.engine)
        record = self.engine.instructions.issue(aircraft, "ATC", "ARR1 maintain 5000",
                                                parameters={"altitude_ft": 5000})
        self.store.record_readback(record["command_id"], "ARR1", "Say again", False)
        self.store.set_execution_status(record["command_id"], "DISPATCHED")
        command = self.store.snapshot(self.engine)["commands"][0]
        self.assertEqual(command["readback_status"], "INCORRECT")
        self.assertEqual(command["execution_status"], "DISPATCHED")
        self.assertFalse(command["acknowledged"])

    def test_autonomous_test_tower_command_does_not_wait_for_operator_readback(self):
        aircraft = self.aircraft[1]
        transaction = {
            "transaction_id": "auto-tx", "command_id": "auto-command",
            "callsign": aircraft.callsign, "instruction": "DEP1 cleared for takeoff runway 27",
            "parameters": {"runway": "27"}, "autonomous": True,
        }
        self.store.record_transaction_command(transaction, aircraft)
        snapshot = self.store.snapshot(self.engine)
        command = next(item for item in snapshot["commands"]
                       if item["command_id"] == "auto-command")
        message = next(item for item in snapshot["channels"]["TOWER"]["messages"]
                       if item["command_id"] == "auto-command")
        self.assertEqual(command["readback_status"], "NOT_REQUIRED")
        self.assertEqual(message["readback_status"], "NOT_REQUIRED")

    def test_command_begins_with_callsign_and_spoken_identity_uses_known_flight_data(self):
        aircraft = self.aircraft[0]
        aircraft.airline = "Qatar Airways"
        aircraft.flight_number = "126"
        self.store.sync_aircraft(self.engine)
        record = self.engine.instructions.issue(
            aircraft, "ATC", "descend to 5000 feet", parameters={"altitude_ft": 5000},
        )
        tx = self.store.snapshot(self.engine)
        message = next(m for m in tx["channels"]["ARRIVAL"]["messages"]
                       if m["command_id"] == record["command_id"])
        self.assertTrue(message["text"].startswith("ARR1,"))
        self.assertEqual(message["metadata"]["spoken_callsign"], "Qatar Airways 126")
        self.assertFalse(any(m["speaker_type"] == "PILOT" for m in
                             tx["channels"]["ARRIVAL"]["messages"]))

    def test_snapshot_uses_scan_and_returns_503_when_redis_is_unavailable(self):
        from fastapi import HTTPException
        from app.api import ai
        with patch.object(ai.redis_client, "scan_iter", side_effect=__import__("redis").ConnectionError("down")):
            with self.assertRaises(HTTPException) as caught:
                ai.airspace_snapshot()
        self.assertEqual(caught.exception.status_code, 503)


if __name__ == "__main__":
    unittest.main()
