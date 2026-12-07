import json
import unittest
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import patch

from app.intelligence.aircraft_state import AircraftState
from app.simulation.atc_communication import AtcCommunication
from app.simulation.atc_operations import AtcOperations


def completed_future(value):
    future = Future()
    future.set_result(value)
    return future


def invoked_future(function, *args):
    future = Future()
    try:
        future.set_result(function(*args))
    except Exception as error:
        future.set_exception(error)
    return future


class Graph:
    nodes = {"A": {"lat": 1, "lon": 1}, "B": {"lat": 2, "lon": 2}}

    @staticmethod
    def neighbors(_node):
        return ["B"]


class AtcOperationsTests(unittest.TestCase):
    def test_readback_accepts_rounded_radio_speed_without_changing_parameter(self):
        transaction = {"parameters": {"speed_kts": 180.6}}
        missing = AtcOperations._missing_elements(
            transaction, "AIC123 maintain 181 knots", "AIC123")
        self.assertEqual(missing, [])
        self.assertEqual(transaction["parameters"]["speed_kts"], 180.6)

    def setUp(self):
        self.ops = AtcOperations()
        import sqlite3
        self.connection = sqlite3.connect(":memory:")
        self.aircraft = AircraftState(
            callsign="AIC123", aircraft_type="A320", lat=1, lon=1,
            altitude_ft=10000, speed_kts=200, heading_deg=90,
            vertical_speed_fpm=0, phase="ARRIVAL", state="ENROUTE",
            route=["A", "B"], route_index=0, assigned_node="A", target_node="B",
        )
        self.engine = SimpleNamespace(
            scheduler=SimpleNamespace(db=SimpleNamespace(conn=self.connection)),
            manager=SimpleNamespace(all=lambda: [self.aircraft]), graph=Graph(),
            runway=SimpleNamespace(ident="27"),
            runway_manager=SimpleNamespace(owner=None, snapshot=lambda: {"owner": None}),
            arrival_routes={}, arrival_profiles={}, departure_routes={},
            instructions=SimpleNamespace(issue=lambda *args, **kwargs: None),
        )
        self.communication = AtcCommunication()
        self.communication.bind_engine(self.engine)
        import importlib
        operations_module = importlib.import_module("app.simulation.atc_operations")
        self.original_communication = operations_module.atc_communication
        operations_module.atc_communication = self.communication
        self.ops._executor.submit = lambda *_args, **_kwargs: completed_future(None)

    def tearDown(self):
        import importlib
        operations_module = importlib.import_module("app.simulation.atc_operations")
        operations_module.atc_communication = self.original_communication
        self.connection.close()

    def decision(self, parameters=None, callsign="AIC123"):
        return json.dumps({
            "callsign": callsign, "instruction": f"{callsign} descend to FL160",
            "parameters": parameters or {"altitude_ft": 16000},
            "reason": "Traffic sequencing", "confidence": 0.9,
            "expected_outcome": "Maintain separation", "assumptions": [], "context": {},
        })

    def begin(self, parameters=None):
        with (patch("app.simulation.atc_operations.groq_client.generate_atc_decision",
                    return_value=self.decision(parameters)),
              patch.object(self.ops._executor, "submit",
                           side_effect=invoked_future)):
            tx = self.ops.start(self.engine, "AIC123", "ARRIVALS")
        tx = self.ops.poll(self.engine)
        self.assertEqual(tx["state"], "AWAITING_READBACK")
        return tx

    def test_arrival_departure_modes_and_shared_aircraft(self):
        with self.assertRaises(ValueError):
            self.ops.start(self.engine, "AIC123", "DEPARTURES")
        self.aircraft.phase = "DEPARTURE"
        self.aircraft.departure_queue_state = "DEPARTED"
        with (patch("app.simulation.atc_operations.groq_client.generate_atc_decision",
                    return_value=self.decision()),
              patch.object(self.ops._executor, "submit",
                           side_effect=lambda function, *args, **kwargs:
                           completed_future(function(*args, **kwargs)))):
            tx = self.ops.start(self.engine, "AIC123", "DEPARTURES")
        self.assertEqual(tx["situation"]["eligible_aircraft"][0]["callsign"],
                         self.aircraft.callsign)

    def test_second_aircraft_cannot_start_before_first_is_resolved(self):
        self.begin()
        other = AircraftState(
            callsign="AIC456", aircraft_type="A320", lat=2, lon=2,
            altitude_ft=12000, speed_kts=210, heading_deg=90,
            vertical_speed_fpm=0, phase="ARRIVAL", state="ENROUTE",
        )
        self.engine.manager.all = lambda: [self.aircraft, other]
        with self.assertRaises(RuntimeError):
            self.ops.start(self.engine, "AIC456", "ARRIVALS")

    def test_ai_selects_exactly_one_aircraft_from_eligible_mode(self):
        other = AircraftState(
            callsign="AIC456", aircraft_type="A320", lat=2, lon=2,
            altitude_ft=12000, speed_kts=210, heading_deg=90,
            vertical_speed_fpm=0, phase="ARRIVAL", state="ENROUTE",
        )
        self.engine.manager.all = lambda: [self.aircraft, other]
        with (patch("app.simulation.atc_operations.groq_client.generate_atc_decision",
                    return_value=self.decision(callsign="AIC456")),
              patch.object(self.ops._executor, "submit",
                           side_effect=lambda function, *args, **kwargs:
                           completed_future(function(*args, **kwargs)))):
            self.ops.start(self.engine, None, "ARRIVALS")
        tx = self.ops.poll(self.engine)
        self.assertEqual(tx["callsign"], "AIC456")
        self.assertEqual(tx["state"], "AWAITING_READBACK")

    def test_correct_readback_dispatches_once_and_observes_execution_separately(self):
        tx = self.begin()
        self.engine.instructions.issue = unittest.mock.Mock()
        self.aircraft.assign_altitude = unittest.mock.Mock()
        result = self.ops.submit_readback(
            self.engine, tx["transaction_id"], "event-1",
            "Descending to flight level one six zero, A I C one two three",
        )
        self.assertEqual(result["state"], "EXECUTING")
        self.assertTrue(result["execution"]["accepted"])
        self.engine.instructions.issue.assert_called_once()
        repeated = self.ops.submit_readback(
            self.engine, tx["transaction_id"], "event-1", "duplicate event",
        )
        self.assertEqual(repeated["state"], "EXECUTING")
        self.engine.instructions.issue.assert_called_once()
        self.assertEqual(self.ops.snapshot(self.engine)["active_transaction"]["state"],
                         "EXECUTING")
        self.aircraft.altitude_ft = 16000
        self.assertEqual(self.ops.snapshot(self.engine)["active_transaction"]["state"],
                         "EXECUTION_CONFIRMED")

    def test_speech_rates_are_independent_and_configurable(self):
        from pathlib import Path
        html = Path("static/operations.html").read_text(encoding="utf-8-sig")
        self.assertIn("atcSpeechRate=1.32,pilotSpeechRate=1.32", html)
        self.assertIn("utterance.rate=item.speakerType==='PILOT'?pilotSpeechRate:atcSpeechRate", html)
        self.assertIn('Math.round(Number(n))', html)
        self.assertIn("$('atcRate').onchange", html)
        self.assertIn("$('pilotRate').onchange", html)

    def test_addressed_radio_command_does_not_generate_simulated_pilot_response(self):
        tx = self.begin({"altitude_ft": 16000})
        messages = self.communication.snapshot(self.engine)["channels"]["ARRIVAL"]["messages"]
        atc = next(message for message in messages
                   if message["speaker_type"] == "ATC" and message["command_id"] == tx["command_id"])
        self.assertTrue(atc["text"].startswith("AIC123,"))
        self.assertEqual(atc["command_id"], tx["command_id"])
        self.assertFalse(any(message["speaker_type"] == "PILOT"
                             and message["command_id"] == tx["command_id"]
                             for message in messages))
        self.assertFalse(self.communication.snapshot(self.engine)["commands"][0]["acknowledged"])

    def test_addressed_command_does_not_change_acknowledgement_or_execution(self):
        tx = self.begin({"altitude_ft": 16000})
        messages = self.communication.snapshot(self.engine)["channels"]["ARRIVAL"]["messages"]
        atc = next(message for message in messages
                   if message["speaker_type"] == "ATC" and message["command_id"] == tx["command_id"])
        self.assertTrue(atc["text"].startswith("AIC123,"))
        self.assertEqual(atc["command_id"], tx["command_id"])
        command = self.communication.snapshot(self.engine)["commands"][0]
        self.assertFalse(command["acknowledged"])
        self.assertEqual(command["execution_status"], "NOT_DISPATCHED")

    def test_wrong_callsign_and_missing_altitude_require_correction(self):
        tx = self.begin()
        result = self.ops.submit_readback(
            self.engine, tx["transaction_id"], "event-2", "Descending FL160, XYZ999",
        )
        self.assertEqual(result["state"], "READBACK_CORRECTION_REQUIRED")
        self.assertFalse(result["validation"]["accepted"])
        self.assertTrue(any("AIC123" in item for item in result["validation"]["missing"]))
        corrected = self.ops.submit_readback(
            self.engine, tx["transaction_id"], "event-3",
            "AIC123 descending flight level one six zero",
        )
        self.assertEqual(corrected["state"], "EXECUTING")

    def test_performance_rejection_does_not_partially_apply(self):
        tx = self.begin({"altitude_ft": 16000, "heading_deg": 400})
        self.aircraft.assign_altitude = unittest.mock.Mock()
        result = self.ops.submit_readback(
            self.engine, tx["transaction_id"], "event-4",
            "AIC123 16000 feet 400 degrees",
        )
        self.assertEqual(result["state"], "FAILED")
        self.aircraft.assign_altitude.assert_not_called()
        self.assertIn("Heading", result["error"])

    def test_transaction_cancellation_and_aircraft_disappearance(self):
        tx = self.begin()
        cancelled = self.ops.cancel(tx["transaction_id"])
        self.assertEqual(cancelled["state"], "CANCELLED")
        tx2 = self.ops.start(self.engine, "AIC123", "ARRIVALS")
        self.engine.manager.all = lambda: []
        self.ops._pending["future"] = completed_future(None)
        failed = self.ops.poll(self.engine)
        self.assertEqual(failed["state"], "FAILED")
        self.assertIn("disappeared", failed["error"])

    def test_ai_timeout_fails_without_advancing(self):
        tx = self.ops.start(self.engine, "AIC123", "ARRIVALS")
        self.ops._pending["started_epoch"] -= 20
        self.ops._pending["future"] = Future()
        failed = self.ops.poll(self.engine)
        self.assertEqual(failed["state"], "FAILED")
        self.assertIn("timed out", failed["error"])

    def test_departure_and_arrival_cannot_overlap_same_channel(self):
        self.begin()
        self.aircraft.phase = "DEPARTURE"
        self.aircraft.departure_queue_state = "DEPARTED"
        with self.assertRaises(RuntimeError):
            self.ops.start(self.engine, "AIC123", "DEPARTURES")

    def test_stale_situation_is_rejected_before_execution(self):
        tx = self.begin()
        self.aircraft.route_index = 1
        result = self.ops.submit_readback(
            self.engine, tx["transaction_id"], "event-stale",
            "AIC123 descending FL160",
        )
        self.assertEqual(result["state"], "FAILED")
        self.assertIn("situation changed", result["error"])

    def test_tower_uses_gemini_first_and_reports_groq_fallback(self):
        candidate = self.aircraft
        recommendation = json.loads(self.decision({"runway": "27"}))
        provider = SimpleNamespace(api_key="key", model="gemini-test",
                                   decide=lambda _payload: recommendation)
        with (patch("app.simulation.atc_operations.atc_orchestrator.provider", provider),
              patch("app.simulation.atc_operations.groq_client.generate_atc_decision",
                    side_effect=AssertionError("Groq should not be called"))):
            result = self.ops._tower_recommendation(
                {"active_runway": "27"}, [candidate], "prompt", "line_up")
        self.assertEqual(result["provider"], "Gemini")
        self.assertFalse(result["fallback_used"])

        invalid_provider = SimpleNamespace(api_key="key", model="gemini-test",
                                           decide=lambda _payload: {"invalid": True})
        with (patch("app.simulation.atc_operations.atc_orchestrator.provider", invalid_provider),
              patch("app.simulation.atc_operations.groq_client.generate_atc_decision_with_diagnostics",
                    return_value=(self.decision({"runway": "27"}),
                                  [{"provider": "Groq", "model": "groq-test",
                                    "outcome": "successful"}]))):
            result = self.ops._tower_recommendation(
                {"active_runway": "27"}, [candidate], "prompt", "line_up")
        self.assertEqual(result["provider"], "Groq")
        self.assertTrue(result["fallback_used"])

    def test_tower_fails_closed_if_gemini_and_groq_fail(self):
        provider = SimpleNamespace(api_key="key", model="gemini-test",
                                   decide=lambda _payload: (_ for _ in ()).throw(TimeoutError()))
        with (patch("app.simulation.atc_operations.atc_orchestrator.provider", provider),
              patch("app.simulation.atc_operations.groq_client.generate_atc_decision_with_diagnostics",
                    return_value=(None, [{"provider": "Groq", "model": "groq-test",
                                          "outcome": "errored", "error": "offline"}]))):
            from app.simulation.atc_operations import TowerProviderFailure
            with self.assertRaises(TowerProviderFailure) as caught:
                self.ops._tower_recommendation(
                    {"active_runway": "27"}, [self.aircraft], "prompt", "line_up")
            self.assertEqual([item["provider"] for item in caught.exception.attempts],
                             ["Gemini", "Groq"])

    def test_takeoff_tower_intent_includes_waiting_clearance_aircraft(self):
        self.aircraft.phase = "DEPARTURE"
        self.aircraft.departure_queue_state = "AWAITING_TAKEOFF_CLEARANCE"
        self.assertTrue(self.ops._eligible(self.aircraft, "TOWER", "takeoff"))
        self.assertFalse(self.ops._eligible(self.aircraft, "TOWER", "line_up"))

    def test_takeoff_intent_requires_valid_readback_and_engine_safety_acceptance(self):
        self.aircraft.phase = "DEPARTURE"
        self.aircraft.departure_queue_state = "AWAITING_TAKEOFF_CLEARANCE"
        recommendation = json.loads(self.decision({"runway": "27"}))
        provider = SimpleNamespace(api_key="key", model="gemini-test",
                                   decide=lambda _payload: recommendation)
        self.engine.tower_takeoff_clearance = unittest.mock.Mock(
            return_value=(False, "runway traffic check failed"))
        with (patch("app.simulation.atc_operations.atc_orchestrator.provider", provider),
              patch.object(self.ops._executor, "submit",
                           side_effect=lambda function, *args, **kwargs:
                           completed_future(function(*args, **kwargs)))):
            tx = self.ops.start(self.engine, "AIC123", "TOWER", "takeoff")
            tx = self.ops.poll(self.engine)
        self.assertEqual(tx["provider"], "Gemini")
        self.assertFalse(tx["fallback_used"])
        rejected = self.ops.submit_readback(
            self.engine, tx["transaction_id"], "bad-readback", "AIC123 runway 9")
        self.assertEqual(rejected["state"], "READBACK_CORRECTION_REQUIRED")
        self.engine.tower_takeoff_clearance.assert_not_called()
        accepted = self.ops.submit_readback(
            self.engine, tx["transaction_id"], "good-readback", "AIC123 runway 27")
        self.assertEqual(accepted["state"], "FAILED")
        self.assertIn("runway traffic check failed", accepted["error"])
        self.engine.tower_takeoff_clearance.assert_called_once_with("AIC123")

    def test_tower_success_keeps_provider_attempt_metadata(self):
        self.aircraft.phase = "DEPARTURE"
        self.aircraft.departure_queue_state = "AWAITING_TAKEOFF_CLEARANCE"
        recommendation = json.loads(self.decision({"runway": "27"}))
        provider = SimpleNamespace(api_key="key", model="gemini-test",
                                   decide=lambda _payload: recommendation)
        with (patch("app.simulation.atc_operations.atc_orchestrator.provider", provider),
              patch.object(self.ops._executor, "submit",
                           side_effect=lambda function, *args, **kwargs:
                           completed_future(function(*args, **kwargs)))):
            self.ops.start(self.engine, "AIC123", "TOWER", "takeoff")
            tx = self.ops.poll(self.engine)
        self.assertEqual(tx["provider"], "Gemini")
        self.assertFalse(tx["fallback_used"])
        self.assertEqual(tx["provider_attempts"][0]["outcome"], "successful")

    def test_failed_tower_transaction_retains_both_provider_outcomes(self):
        self.aircraft.phase = "DEPARTURE"
        self.aircraft.departure_queue_state = "AWAITING_TAKEOFF_CLEARANCE"
        provider = SimpleNamespace(api_key="key", model="gemini-test",
                                   decide=lambda _payload: (_ for _ in ()).throw(
                                       TimeoutError("Gemini timed out")))
        with (patch("app.simulation.atc_operations.atc_orchestrator.provider", provider),
              patch("app.simulation.atc_operations.groq_client.generate_atc_decision_with_diagnostics",
                    return_value=(None, [{"provider": "Groq", "model": "groq-test",
                                          "outcome": "errored", "error": "network unavailable"}])),
              patch.object(self.ops._executor, "submit", side_effect=invoked_future)):
            self.ops.start(self.engine, "AIC123", "TOWER", "takeoff")
            tx = self.ops.poll(self.engine)
        self.assertEqual(tx["state"], "FAILED")
        self.assertEqual(tx["primary_provider"], "Gemini")
        self.assertEqual(tx["primary_model"], "gemini-test")
        self.assertEqual(tx["fallback_provider"], "Groq")
        self.assertEqual(tx["fallback_model"], "openai/gpt-oss-120b")
        self.assertFalse(tx["fallback_used"])
        self.assertTrue(tx["fallback_attempted"])
        self.assertEqual([item["outcome"] for item in tx["provider_attempts"]],
                         ["timed_out", "errored"])
        self.assertIn("Tower provider failure", tx["error"])

    def test_missing_gemini_key_skips_primary_and_uses_groq_backup(self):
        recommendation = json.loads(self.decision({"runway": "27"}))
        provider = SimpleNamespace(api_key="", model="gemini-test",
                                   decide=lambda _payload: self.fail("Gemini must be skipped"))
        with (patch("app.simulation.atc_operations.atc_orchestrator.provider", provider),
              patch("app.simulation.atc_operations.groq_client.generate_atc_decision_with_diagnostics",
                    return_value=(json.dumps(recommendation),
                                  [{"provider": "Groq", "model": "groq-test",
                                    "outcome": "successful"}]))):
            result = self.ops._tower_recommendation(
                {"active_runway": "27"}, [self.aircraft], "prompt", "line_up")
        self.assertEqual(result["provider"], "Groq")
        self.assertTrue(result["fallback_used"])
        self.assertEqual([item["outcome"] for item in result["provider_attempts"]],
                         ["skipped", "successful"])

    def test_invalid_provider_responses_are_reported_separately_from_decision_errors(self):
        from app.simulation.atc_operations import TowerProviderFailure

        provider = SimpleNamespace(api_key="key", model="gemini-test",
                                   decide=lambda _payload: {"unexpected": "shape"})
        with (patch("app.simulation.atc_operations.atc_orchestrator.provider", provider),
              patch("app.simulation.atc_operations.groq_client.generate_atc_decision_with_diagnostics",
                    return_value=(None, [{"provider": "Groq", "model": "groq-test",
                                          "outcome": "invalid_response"}]))):
            with self.assertRaises(TowerProviderFailure) as caught:
                self.ops._tower_recommendation(
                    {"active_runway": "27"}, [self.aircraft], "prompt", "line_up")
        assert "Tower providers returned invalid responses" in str(caught.exception)

    def test_invalid_ai_decision_reason_is_distinct_from_provider_failure(self):
        self.aircraft.phase = "DEPARTURE"
        self.aircraft.departure_queue_state = "AWAITING_TAKEOFF_CLEARANCE"
        good_decision = json.loads(self.decision({"runway": "27"}))
        bad_runway = {**good_decision, "parameters": {"runway": "09"}}
        with patch.object(self.ops._executor, "submit",
                          side_effect=lambda *_args, **_kwargs: completed_future(None)):
            self.ops.start(self.engine, "AIC123", "TOWER", "takeoff")
        self.ops._pending["future"] = completed_future({
            "decision": bad_runway, "provider": "Gemini", "model": "gemini-test",
            "fallback_used": False, "provider_attempts": [],
        })
        failed = self.ops.poll(self.engine)
        self.assertEqual(failed["state"], "FAILED")
        self.assertIn("Invalid AI decision", failed["error"])

    def test_arrival_decisions_remain_on_groq_path(self):
        with (patch("app.simulation.atc_operations.groq_client.generate_atc_decision",
                    return_value=self.decision()),
              patch("app.simulation.atc_operations.atc_orchestrator.provider.decide",
                    side_effect=AssertionError("Gemini is Tower-only")),
              patch.object(self.ops._executor, "submit",
                           side_effect=lambda function, *args, **kwargs:
                           completed_future(function(*args, **kwargs)))):
            tx = self.ops.start(self.engine, "AIC123", "ARRIVALS")
            tx = self.ops.poll(self.engine)
        self.assertEqual(tx["provider"], "Groq")
        self.assertEqual(tx["state"], "AWAITING_READBACK")

    def test_departure_sid_context_is_used_for_tower_departures(self):
        self.aircraft.phase = "DEPARTURE"
        self.aircraft.departure_route_id = "SID-A"
        self.aircraft.departure_profile = [{"waypoint": "B", "alt_ft": 5000}]
        self.aircraft.target_node = "B"
        self.engine.departure_routes = {"SID-A": {"route_id": "SID-A", "name": "SID A"}}
        context = self.ops._procedure_context(self.engine, self.aircraft, "TOWER")
        self.assertEqual(context["sid_id"], "SID-A")
        self.assertEqual(context["active_profile_restrictions"][0]["alt_ft"], 5000)

    def test_departure_decisions_remain_on_groq_path(self):
        self.aircraft.phase = "DEPARTURE"
        self.aircraft.departure_queue_state = "DEPARTED"
        with (patch("app.simulation.atc_operations.groq_client.generate_atc_decision",
                    return_value=self.decision()),
              patch("app.simulation.atc_operations.atc_orchestrator.provider.decide",
                    side_effect=AssertionError("Gemini is Tower-only")),
              patch.object(self.ops._executor, "submit",
                           side_effect=lambda function, *args, **kwargs:
                           completed_future(function(*args, **kwargs)))):
            tx = self.ops.start(self.engine, "AIC123", "DEPARTURES")
            tx = self.ops.poll(self.engine)
        self.assertEqual(tx["provider"], "Groq")
        self.assertEqual(tx["state"], "AWAITING_READBACK")

    def test_tower_ui_submits_transaction_and_operator_readback(self):
        from pathlib import Path
        page = (Path(__file__).parents[1] / "static" / "tower.html").read_text(encoding="utf-8")
        self.assertIn("/simulation/atc/transactions", page)
        self.assertIn("/simulation/atc/transactions/readback", page)
        self.assertNotIn("/simulation/tower/''+endpoint", page)


if __name__ == "__main__":
    unittest.main()
