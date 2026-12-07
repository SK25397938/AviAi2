"""Single outstanding ATC communication transaction coordinator."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import RLock
from uuid import uuid4
import json
import logging
import re
import time

from app.intelligence.mistral import client as groq_client
from app.simulation.atc_communication import atc_communication
from app.simulation.atc_orchestrator import atc_orchestrator


ACTIVE_STATES = {
    "AIRCRAFT_SELECTED", "AI_DECIDING", "COMMAND_GENERATED",
    "CONTROLLER_SPEAKING", "AWAITING_READBACK", "VALIDATING_READBACK",
    "READBACK_CORRECTION_REQUIRED", "READBACK_ACCEPTED", "EXECUTING",
}
TERMINAL_STATES = {"EXECUTION_CONFIRMED", "ADVISORY_ONLY", "FAILED", "CANCELLED"}


class TowerProviderFailure(RuntimeError):
    def __init__(self, attempts):
        self.attempts = attempts
        categories = {item.get("outcome") for item in attempts}
        details = "; ".join(
            f"{item.get('provider')} {item.get('outcome')}: "
            f"{item.get('error') or item.get('reason') or item.get('error_type') or 'no usable recommendation'}"
            for item in attempts
        )
        if categories & {"errored", "timed_out"}:
            message = "Tower provider failure: " + details
        elif categories == {"skipped"}:
            message = "Tower providers unavailable: " + details
        else:
            message = "Tower providers returned invalid responses: " + details
        super().__init__(message)


class AtcOperations:
    """Coordinates one readback-validated command across arrivals/departures."""

    def __init__(self):
        self._lock = RLock()
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="atc-ops-ai")
        self._pending = None
        self._transactions = []
        self._seen_events = set()
        self._event_results = {}
        self.execution_timeout_seconds = 30.0
        self.autonomous_retry_seconds = 3.0
        self._autonomous_retry_after = 0.0
        self._autonomous_failure_seen = set()

    def snapshot(self, engine):
        with self._lock:
            if self._pending and self._pending["state"] == "EXECUTING":
                self._observe_execution(engine)
            active = self._pending
            return {
                "connection": "connected",
                "ai_provider": "Gemini",
                "provider_configuration": {
                    "gemini": {"configured": bool(getattr(
                        atc_orchestrator.provider, "api_key", None)),
                        "model": getattr(atc_orchestrator.provider, "model", None)},
                    "groq": {"configured": bool(getattr(groq_client, "API_KEY", "")),
                        "model": getattr(groq_client, "MODEL", None)},
                },
                "speech_mode": "text_only",
                "active_transaction": self._public(active) if active else None,
                "history": [self._public(item) for item in self._transactions[-100:]],
            }

    def start(self, engine, callsign, mode, intent=None, autonomous=False):
        mode = str(mode).upper()
        if mode not in {"ARRIVALS", "DEPARTURES", "TOWER"}:
            raise ValueError("Mode must be ARRIVALS, DEPARTURES, or TOWER")
        intent = str(intent).lower() if intent else None
        if intent not in {None, "line_up", "takeoff"}:
            raise ValueError("Tower intent must be line_up or takeoff")
        if intent and mode != "TOWER":
            raise ValueError("Tower intent is only valid in TOWER mode")
        if mode == "TOWER" and intent and getattr(engine, "session_mode", None) == "TEST":
            autonomous = True
        if autonomous and (mode != "TOWER" or getattr(engine, "session_mode", None) != "TEST"):
            raise ValueError("Autonomous Tower decisions are only available in Test Mode")
        with self._lock:
            if self._pending and self._pending["state"] in ACTIVE_STATES:
                raise RuntimeError("Another ATC command transaction is unresolved")
        eligible = [item for item in engine.manager.all()
                    if self._eligible(item, mode, intent)]
        if callsign:
            aircraft = next((item for item in eligible
                             if item.callsign.upper() == str(callsign).upper()), None)
            if aircraft is None:
                raise ValueError(f"Aircraft {callsign} is not awaiting {mode.lower()} instructions")
            candidates = [aircraft]
        else:
            candidates = eligible
            if not candidates:
                raise ValueError(f"No aircraft is awaiting {mode.lower()} instructions")
        with self._lock:
            if self._pending and self._pending["state"] in ACTIVE_STATES:
                raise RuntimeError("Another ATC command transaction is unresolved")
            situation = self._situation(engine, candidates, mode)
            situation["tower_intent"] = intent
            situation["active_runway"] = str(getattr(engine.runway, "ident", "27"))
            transaction = {
                "transaction_id": uuid4().hex,
                "timestamp": self._now(),
                "callsign": aircraft.callsign if callsign else None,
                "candidate_callsigns": [item.callsign for item in candidates],
                "mode": mode,
                "intent": intent,
                "autonomous": bool(autonomous),
                "state": "AI_DECIDING",
                "situation": situation,
                "decision": None,
                "instruction": None,
                "parameters": None,
                "readback": None,
                "validation": None,
                "execution": {"dispatched": False, "accepted": False, "observed": False},
                "error": None,
                "provider_attempts": [],
                "future": None,
                "started_monotonic": time.monotonic(),
            }
            prompt = self._decision_prompt(situation)
            if mode == "TOWER":
                transaction["primary_provider"] = "Gemini"
                transaction["primary_model"] = getattr(atc_orchestrator.provider, "model", "unknown")
                transaction["fallback_provider"] = "Groq"
                transaction["fallback_model"] = groq_client.MODEL
                transaction["fallback_used"] = False
                transaction["fallback_attempted"] = False
                transaction["future"] = self._executor.submit(
                    self._tower_recommendation, situation, candidates, prompt, intent)
            else:
                transaction["provider"] = "Groq"
                transaction["model"] = groq_client.MODEL
                transaction["future"] = self._executor.submit(
                    groq_client.generate_atc_decision, prompt
                )
            self._pending = transaction
            self._transactions.append(transaction)
            self._trim()
            return self._public(transaction)

    def advance_test_tower(self, engine):
        """Advance autonomous Test Mode Tower work through the shared ATC transaction."""
        if getattr(engine, "session_mode", None) != "TEST":
            return None
        with self._lock:
            transaction = self._pending
            if transaction and transaction["state"] in ACTIVE_STATES:
                if not transaction.get("autonomous"):
                    return self._public(transaction)
                if transaction["state"] == "AI_DECIDING":
                    self.poll(engine)
                    transaction = self._pending
                elif transaction["state"] == "EXECUTING":
                    self.poll(engine)
                    transaction = self._pending
                if transaction and transaction["state"] == "AWAITING_READBACK":
                    self._dispatch_autonomous_test_command(engine, transaction)
                    transaction = self._public(transaction)
                return transaction

            if transaction and transaction.get("autonomous") and transaction["state"] == "FAILED":
                transaction_id = transaction["transaction_id"]
                if transaction_id not in self._autonomous_failure_seen:
                    self._autonomous_failure_seen.add(transaction_id)
                    self._autonomous_retry_after = time.monotonic() + self.autonomous_retry_seconds
                    logging.getLogger(__name__).warning(
                        "Autonomous Test Tower command failed callsign=%s intent=%s error=%s; retrying after cooldown",
                        transaction.get("callsign"), transaction.get("intent"), transaction.get("error"))
            if time.monotonic() < self._autonomous_retry_after:
                return self._public(transaction) if transaction else None

            queue = getattr(engine, "departure_queue", None)
            entry = queue.first() if queue is not None else None
            if not entry or entry.get("aircraft") is None:
                return self._public(transaction) if transaction else None
            aircraft = entry["aircraft"]
            if entry.get("state") == "HOLDING_AT_H10":
                intent = "line_up"
            elif entry.get("state") == "AWAITING_TAKEOFF_CLEARANCE":
                intent = "takeoff"
            else:
                return self._public(transaction) if transaction else None
            if not self._autonomous_tower_safe(engine, entry, aircraft, intent):
                return self._public(transaction) if transaction else None
            transaction = self.start(engine, aircraft.callsign, "TOWER", intent, autonomous=True)
            if transaction and transaction.get("state") == "AWAITING_READBACK":
                route = engine.departure_routes.get(
                    getattr(aircraft, "departure_route_id", None), {})
                if intent == "line_up":
                    transaction["instruction"] = "Line up and wait runway 27."
                else:
                    transaction["instruction"] = (
                        f"Cleared for takeoff runway 27, SID {route.get('name', entry['route_name'])}."
                    )
                transaction["parameters"] = {"runway": "27"}
                try:
                    atc_communication.record_transaction_command(transaction, aircraft)
                except RuntimeError:
                    pass
            return transaction

    def _dispatch_autonomous_test_command(self, engine, transaction):
        queue = getattr(engine, "departure_queue", None)
        entry = queue.first() if queue is not None else None
        aircraft = next((item for item in engine.manager.all()
                         if item.callsign.upper() == str(transaction.get("callsign", "")).upper()), None)
        if (not entry or not aircraft or entry.get("callsign") != aircraft.callsign
                or not self._eligible(aircraft, "TOWER", transaction.get("intent"))
                or not self._autonomous_tower_safe(
                    engine, entry, aircraft, transaction.get("intent"))):
            transaction["state"] = "CANCELLED"
            transaction["error"] = "Test Mode Tower safety or queue state changed before dispatch"
            atc_communication.cancel_command(transaction.get("command_id"))
            return
        original = next((item for item in transaction["situation"]["eligible_aircraft"]
                         if item["callsign"].upper() == aircraft.callsign.upper()), {})
        if (aircraft.phase != original.get("phase")
                or aircraft.route != original.get("route")
                or aircraft.route_index != original.get("route_index")
                or aircraft.target_node != original.get("target_node")):
            transaction["state"] = "CANCELLED"
            transaction["error"] = "Test Mode Tower situation changed before dispatch"
            atc_communication.cancel_command(transaction.get("command_id"))
            return
        transaction["validation"] = {"accepted": True, "missing": [],
                                     "method": "AUTONOMOUS_TEST"}
        transaction["state"] = "READBACK_ACCEPTED"
        self._dispatch(engine, aircraft, transaction)

    @staticmethod
    def _autonomous_tower_safe(engine, entry, aircraft, intent):
        from app.simulation.tower_runway_prediction import departure_availability

        if (not entry or engine.departure_queue.first() is not entry
                or entry.get("callsign") != aircraft.callsign):
            return False
        runway_state = getattr(engine.runway_manager, "state", "AVAILABLE")
        if runway_state == "ARRIVAL_OCCUPIED":
            return False
        if (engine.runway_manager.owner is not None
                and runway_state != "ARRIVAL_RESERVED"):
            return False
        if any(getattr(item, "separation_status", None) == "CRITICAL CONFLICT"
               for item in engine.manager.all()):
            return False
        if not departure_availability(engine, aircraft)["available"]:
            return False
        if intent == "takeoff" and not engine._tower_takeoff_safe(aircraft):
            return False
        return True

    @staticmethod
    def _tower_recommendation(situation, candidates, prompt, intent=None):
        """Gemini is primary; a failed or invalid answer is retried through Groq."""
        payload = {"event": "tower_atc_transaction", "intent": intent,
                   "situation": situation, "instructions": prompt}
        allowed = {"callsign", "instruction", "parameters", "reason", "confidence",
                   "expected_outcome", "assumptions", "context"}
        allowed_callsigns = {str(item.callsign).upper() for item in candidates}

        def valid(value):
            value = json.loads(value) if isinstance(value, str) else value
            if not isinstance(value, dict) or set(value) != allowed:
                return None
            if str(value.get("callsign", "")).upper() not in allowed_callsigns:
                return None
            if not isinstance(value.get("instruction"), str) or not value["instruction"].strip():
                return None
            candidate = next(item for item in candidates
                             if str(item.callsign).upper() ==
                             str(value["callsign"]).upper())
            AtcOperations._validate_decision(value, candidate, "TOWER")
            params = value.get("parameters")
            if not isinstance(params, dict) or not params:
                return None
            if intent:
                active_runway = str(situation.get("active_runway", "27")).upper()
                extra_keys = set(params) - {"runway"}
                if intent == "takeoff" and extra_keys == {"sid_id"}:
                    if str(params.get("sid_id", "")) != str(getattr(candidate, "departure_route_id", "")):
                        return None
                elif extra_keys:
                    return None
                if "runway" not in params:
                    return None
                raw_runway = str(params["runway"]).strip().upper()
                normalized_runway = re.sub(r"^(?:RWY|RUNWAY)\s*", "", raw_runway)
                if normalized_runway != active_runway:
                    return None
                value = {**value, "parameters": {"runway": active_runway}}
            return value

        attempts = []

        def record(diagnostic):
            diagnostic = dict(diagnostic)
            final_outcome = diagnostic.get("outcome")
            diagnostic.setdefault("outcomes", (
                ["skipped"] if final_outcome == "skipped" else
                ["called", final_outcome] if final_outcome in {
                    "successful", "timed_out", "errored", "invalid_response"} else
                [final_outcome]
            ))
            attempts.append(diagnostic)
            logging.getLogger(__name__).log(
                logging.INFO if diagnostic.get("outcome") in {"successful", "skipped"}
                else logging.WARNING,
                "Tower provider outcome provider=%s model=%s outcome=%s status_code=%s error_type=%s error=%s",
                diagnostic.get("provider"), diagnostic.get("model"),
                diagnostic.get("outcome"), diagnostic.get("status_code"),
                diagnostic.get("error_type"),
                diagnostic.get("error", diagnostic.get("reason")))

        provider = atc_orchestrator.provider
        if not getattr(provider, "api_key", None):
            record({"provider": "Gemini", "model": getattr(provider, "model", "unknown"),
                    "outcome": "skipped", "reason": "API key is not configured"})
        else:
            try:
                diagnostic_method = getattr(provider, "decide_with_diagnostics", None)
                if callable(diagnostic_method):
                    raw, diagnostic = diagnostic_method(payload)
                else:
                    raw = provider.decide(payload)
                    diagnostic = {"provider": "Gemini",
                                  "model": getattr(provider, "model", "unknown"),
                                  "outcome": "called" if raw is not None else "errored",
                                  "reason": "Provider returned no recommendation" if raw is None else None}
                try:
                    recommendation = valid(raw) if raw is not None else None
                except (TypeError, ValueError) as error:
                    recommendation = None
                    diagnostic = {**diagnostic, "outcome": "invalid_response",
                                  "reason": f"Recommendation validation failed ({type(error).__name__})"}
                if raw is not None and recommendation is None:
                    diagnostic = {**diagnostic, "outcome": "invalid_response",
                                  "reason": diagnostic.get("reason") or
                                  "Recommendation did not satisfy Tower schema and constraints"}
                elif recommendation is not None and diagnostic.get("outcome") == "called":
                    diagnostic = {**diagnostic, "outcome": "successful"}
                record(diagnostic)
                if recommendation is not None:
                    return {"decision": recommendation, "provider": "Gemini",
                            "model": getattr(provider, "model", "unknown"),
                            "fallback_used": False, "provider_attempts": attempts}
            except Exception as error:
                from app.simulation.atc_orchestrator import _safe_provider_error
                timed_out = isinstance(error, TimeoutError)
                record({"provider": "Gemini", "model": getattr(provider, "model", "unknown"),
                        "outcome": "timed_out" if timed_out else "errored",
                        "error_type": type(error).__name__,
                        "error": _safe_provider_error(error, getattr(provider, "api_key", None))})

        try:
            diagnostic_method = getattr(groq_client, "generate_atc_decision_with_diagnostics", None)
            if callable(diagnostic_method):
                raw, groq_attempts = diagnostic_method(prompt)
                groq_attempts = [dict(item) for item in groq_attempts]
            else:
                raw = groq_client.generate_atc_decision(prompt)
                groq_attempts = [{"provider": "Groq", "model": groq_client.MODEL,
                                  "outcome": "called" if raw is not None else "errored",
                                  "reason": "Provider returned no recommendation" if raw is None else None}]
            try:
                recommendation = valid(raw) if raw is not None else None
            except (TypeError, ValueError) as error:
                recommendation = None
                if groq_attempts:
                    groq_attempts[-1] = {**groq_attempts[-1],
                                         "outcome": "invalid_response",
                                         "reason": f"Recommendation validation failed ({type(error).__name__})"}
            if raw is not None and recommendation is None and groq_attempts:
                groq_attempts[-1] = {**groq_attempts[-1], "outcome": "invalid_response",
                                     "reason": groq_attempts[-1].get("reason") or
                                     "Recommendation did not satisfy Tower schema and constraints"}
            elif recommendation is not None and groq_attempts and groq_attempts[-1].get("outcome") == "called":
                groq_attempts[-1] = {**groq_attempts[-1], "outcome": "successful"}
            for diagnostic in groq_attempts:
                record(diagnostic)
            if recommendation is not None:
                selected_model = next((item.get("model") for item in reversed(groq_attempts)
                                       if item.get("outcome") == "successful"),
                                      groq_client.MODEL)
                return {"decision": recommendation, "provider": "Groq",
                        "model": selected_model, "fallback_used": True,
                        "fallback_attempted": True,
                        "provider_attempts": attempts}
        except Exception as error:
            from app.simulation.atc_orchestrator import _safe_provider_error
            record({"provider": "Groq", "model": groq_client.MODEL,
                    "outcome": "timed_out" if isinstance(error, TimeoutError) else "errored",
                    "error_type": type(error).__name__,
                    "error": _safe_provider_error(error, getattr(groq_client, "API_KEY", None))})
        raise TowerProviderFailure(attempts)

    def poll(self, engine):
        with self._lock:
            transaction = self._pending
            if not transaction or transaction["state"] != "AI_DECIDING":
                if transaction and transaction["state"] == "EXECUTING":
                    self._observe_execution(engine)
                return self._public(transaction) if transaction else None
            present = {item.callsign.upper() for item in engine.manager.all()}
            if not (present & {item.upper() for item in transaction.get("candidate_callsigns", [])}):
                self._fail(transaction, "Aircraft disappeared during AI decision")
                return self._public(transaction)
            future = transaction["future"]
            if transaction["mode"] == "TOWER":
                groq_retries = max(0, getattr(groq_client, "MAX_RETRIES", 0))
                groq_model_count = 1 + int(bool(
                    getattr(groq_client, "FALLBACK_MODEL", "")
                    and getattr(groq_client, "FALLBACK_MODEL", "") != getattr(groq_client, "MODEL", "")
                ))
                groq_attempts = (groq_retries + 1) * groq_model_count
                retry_delay_budget = getattr(groq_client, "MAX_RETRY_DELAY_SECONDS", 1.0)
                groq_budget = (
                    getattr(groq_client, "REQUEST_TIMEOUT_SECONDS", 2.5) * groq_attempts
                    + retry_delay_budget * groq_retries * groq_model_count
                )
                provider = atc_orchestrator.provider
                gemini_retries = max(0, getattr(provider, "max_retries", 0))
                gemini_budget = (
                    getattr(provider, "timeout", 3.0) * (gemini_retries + 1)
                    + retry_delay_budget * gemini_retries
                    if getattr(provider, "api_key", None) else 0.0
                )
                timeout_budget = gemini_budget + groq_budget + 1.0
            else:
                groq_attempts = max(1, getattr(groq_client, "MAX_RETRIES", 0) + 1)
                fallback_model = getattr(groq_client, "FALLBACK_MODEL", "")
                if fallback_model and fallback_model != getattr(groq_client, "MODEL", ""):
                    groq_attempts *= 2
                timeout_budget = (
                    getattr(groq_client, "REQUEST_TIMEOUT_SECONDS", 2.5) * groq_attempts + 1.0
                )
            elapsed = time.monotonic() - transaction["started_monotonic"]
            if elapsed > timeout_budget and (
                    transaction["mode"] == "TOWER" or not future.done()):
                future.cancel()
                self._fail(transaction, "AI decision timed out")
                return self._public(transaction)
            if not future.done():
                return self._public(transaction)
            try:
                raw = future.result()
                if transaction["mode"] == "TOWER":
                    transaction["provider"] = raw["provider"]
                    transaction["model"] = raw["model"]
                    transaction["fallback_used"] = raw["fallback_used"]
                    transaction["fallback_attempted"] = raw.get("fallback_attempted", False)
                    transaction["provider_attempts"] = raw.get("provider_attempts", [])
                    decision = raw["decision"]
                else:
                    decision = json.loads(raw) if isinstance(raw, str) else raw
                if not isinstance(decision, dict):
                    raise ValueError("AI returned no structured decision")
                selected_callsign = str(decision.get("callsign", "")).upper()
                allowed_callsigns = {item.upper() for item in
                                     transaction.get("candidate_callsigns", [])}
                if selected_callsign not in allowed_callsigns:
                    raise ValueError("AI selected a callsign outside the eligible candidate set")
                aircraft = next((item for item in engine.manager.all()
                                 if item.callsign.upper() == selected_callsign), None)
                if aircraft is None:
                    self._fail(transaction, "Aircraft disappeared during AI decision")
                    return self._public(transaction)
                self._validate_decision(decision, aircraft, transaction["mode"])
                if transaction["intent"]:
                    runway = str(engine.runway.ident).upper()
                    if str(decision["parameters"].get("runway", "")).upper() != runway:
                        raise ValueError("Tower recommendation does not match the active runway")
            except TowerProviderFailure as error:
                transaction["provider_attempts"] = error.attempts
                transaction["fallback_used"] = any(
                    item.get("provider") == "Groq" and item.get("outcome") == "successful"
                    for item in error.attempts)
                transaction["fallback_attempted"] = any(
                    item.get("provider") == "Groq" for item in error.attempts)
                self._fail(transaction, str(error))
                return self._public(transaction)
            except Exception as error:
                self._fail(transaction, f"Invalid AI decision: {error}")
                return self._public(transaction)
            transaction["decision"] = {
                key: decision.get(key) for key in (
                    "reason", "confidence", "expected_outcome", "assumptions", "context",
                )
            } | {"provider": transaction.get("provider"), "model": transaction.get("model")}
            transaction["callsign"] = aircraft.callsign
            transaction["instruction"] = decision["instruction"].strip()
            transaction["parameters"] = dict(decision["parameters"])
            transaction["command_id"] = uuid4().hex
            transaction["state"] = "AWAITING_READBACK"
            transaction["spoken"] = False
            transaction["frequency"] = atc_communication.frequency_for(aircraft) or getattr(
                aircraft, "communication_frequency", None
            ) or "TOWER"
            try:
                atc_communication.record_transaction_command(transaction, aircraft)
            except RuntimeError:
                pass
            return self._public(transaction)

    def submit_readback(self, engine, transaction_id, event_id, transcript):
        with self._lock:
            if event_id in self._event_results:
                return dict(self._event_results[event_id])
            transaction = self._require(transaction_id, event_id)
            if transaction["state"] not in {"AWAITING_READBACK", "READBACK_CORRECTION_REQUIRED"}:
                raise ValueError("Transaction is not awaiting a readback")
            if not isinstance(transcript, str) or not transcript.strip():
                raise ValueError("Readback transcript is required")
            transaction["state"] = "VALIDATING_READBACK"
            transaction["readback"] = transcript.strip()
            aircraft = next((item for item in engine.manager.all()
                             if item.callsign == transaction["callsign"]), None)
            if aircraft is None:
                self._fail(transaction, "Aircraft disappeared before readback validation")
                result = self._public(transaction)
                self._event_results[event_id] = result
                return result
            original = next((item for item in transaction["situation"]["eligible_aircraft"]
                             if item["callsign"].upper() == aircraft.callsign.upper()), {})
            if (aircraft.phase != original["phase"]
                    or aircraft.route != original["route"]
                    or aircraft.route_index != original["route_index"]
                    or aircraft.target_node != original["target_node"]
                    or not self._eligible(aircraft, transaction["mode"],
                                          transaction.get("intent"))):
                self._fail(transaction, "Operational situation changed during readback")
                result = self._public(transaction)
                self._event_results[event_id] = result
                return result
            missing = self._missing_elements(transaction, transcript, aircraft.callsign)
            transaction["validation"] = {"accepted": not missing, "missing": missing}
            try:
                atc_communication.record_readback(
                    transaction.get("command_id"), aircraft.callsign, transcript,
                    not missing, source="OPERATOR_TEXT",
                )
            except RuntimeError:
                pass
            if missing:
                transaction["state"] = "READBACK_CORRECTION_REQUIRED"
                try:
                    atc_communication.record_correction_request(
                        transaction.get("command_id"), aircraft.callsign,
                        transaction.get("frequency", "ARRIVAL"), missing,
                    )
                except RuntimeError:
                    pass
                result = self._public(transaction)
                self._event_results[event_id] = result
                return result
            transaction["state"] = "READBACK_ACCEPTED"
            if transaction["mode"] == "TOWER" and not transaction.get("intent"):
                transaction["execution"]["advisory_only"] = True
                transaction["state"] = "ADVISORY_ONLY"
                atc_communication.set_execution_status(
                    transaction.get("command_id"), "ADVISORY_ONLY")
                result = self._public(transaction)
                self._event_results[event_id] = result
                return result
            self._dispatch(engine, aircraft, transaction)
            result = self._public(transaction)
            self._event_results[event_id] = result
            return result

    def cancel(self, transaction_id, reason="Cancelled by operator"):
        with self._lock:
            transaction = self._require(transaction_id)
            if transaction["state"] in TERMINAL_STATES:
                return self._public(transaction)
            future = transaction.get("future")
            if future:
                future.cancel()
            transaction["state"] = "CANCELLED"
            transaction["error"] = reason
            atc_communication.cancel_command(transaction.get("command_id"))
            self._pending = transaction
            return self._public(transaction)

    def _dispatch(self, engine, aircraft, transaction):
        params = transaction["parameters"]
        transaction["state"] = "EXECUTING"
        transaction["execution"]["dispatched"] = True
        transaction["execution"]["dispatched_at"] = self._now()
        try:
            performance = self._performance(aircraft)
            # Validate the complete instruction before changing any aircraft
            # state, so a rejected field cannot leave a partial clearance.
            if "altitude_ft" in params:
                altitude = float(params["altitude_ft"])
                if not 0 < altitude <= performance.get("max_cruise_altitude_ft", 60000):
                    raise ValueError("Altitude exceeds aircraft performance limits")
            if "heading_deg" in params:
                heading = float(params["heading_deg"])
                if not 0 <= heading < 360:
                    raise ValueError("Heading must be between 0 and 359 degrees")
            if "speed_kts" in params:
                speed = float(params["speed_kts"])
                if speed <= 0 or speed > performance.get("max_speed_kts", 600):
                    raise ValueError("Speed exceeds aircraft performance limits")
            if "direct_node" in params:
                node = str(params["direct_node"]).upper()
                if node not in engine.graph.nodes:
                    raise ValueError(f"Unknown navigation fix {node}")
                route_index = next((index for index, fix in enumerate(aircraft.route)
                                    if str(fix).upper() == node), None)
                if route_index is None:
                    raise ValueError("Direct fix is not part of the assigned route")
                if route_index != aircraft.route_index + 1:
                    raise ValueError("Direct fix would skip a published route restriction")
                if (aircraft.assigned_node and node != aircraft.assigned_node
                        and node not in engine.graph.neighbors(aircraft.assigned_node)):
                    raise ValueError("Direct fix is not connected from the current position")
            if "runway" in params:
                runway = str(params["runway"]).upper()
                if runway != str(engine.runway.ident).upper():
                    raise ValueError(f"Runway {runway} is unavailable")
                if (transaction["mode"] == "DEPARTURES"
                        and engine.runway_manager.owner not in (None, aircraft.callsign)):
                    raise ValueError("Runway is occupied")
            if "sid_id" in params:
                if str(params["sid_id"]) != str(getattr(aircraft, "departure_route_id", "")):
                    raise ValueError("SID change is not valid for this active route")
            if transaction["intent"]:
                if transaction["intent"] == "line_up":
                    accepted, reason = engine.tower_line_up(aircraft.callsign)
                elif transaction["intent"] == "takeoff":
                    accepted, reason = engine.tower_takeoff_clearance(aircraft.callsign)
                else:
                    raise ValueError("Unsupported Tower action")
                if not accepted:
                    raise ValueError(reason)
                transaction["execution"]["accepted"] = True
                transaction["execution"]["accepted_at"] = self._now()
                transaction["execution_started_epoch"] = time.time()
                transaction["state"] = "EXECUTING"
                atc_communication.set_execution_status(transaction.get("command_id"), "DISPATCHED")
                return
            # Use the existing validated instruction and clearance path.
            if "altitude_ft" in params:
                altitude = float(params["altitude_ft"])
                aircraft.assign_altitude(altitude)
            if "heading_deg" in params:
                aircraft.assign_heading(float(params["heading_deg"]) % 360)
            if "speed_kts" in params:
                speed = float(params["speed_kts"])
                aircraft.assign_speed(speed)
            if "direct_node" in params:
                node = str(params["direct_node"]).upper()
                route_index = next((index for index, fix in enumerate(aircraft.route)
                                    if str(fix).upper() == node), None)
                aircraft.route_index = route_index - 1
                aircraft.clearance.direct_node = node
                aircraft.assign_target(node)
            if "runway" in params:
                runway = str(params["runway"]).upper()
                aircraft.assign_runway(runway)
            aircraft.last_instruction = transaction["instruction"]
            engine.instructions.issue(aircraft, "ATC Operations", transaction["instruction"],
                                      decision_source=transaction.get("provider", "Groq"), committed=True,
                                      parameters=params, command_id=transaction.get("command_id"))
            transaction["execution"]["accepted"] = True
            transaction["execution"]["accepted_at"] = self._now()
            transaction["baseline"] = self._execution_signature(aircraft)
            transaction["execution_started_epoch"] = time.time()
            transaction["state"] = "EXECUTING"
            atc_communication.set_execution_status(transaction.get("command_id"), "DISPATCHED")
        except Exception as error:
            transaction["state"] = "FAILED"
            transaction["error"] = f"Command rejected: {error}"
            atc_communication.set_execution_status(transaction.get("command_id"), "REJECTED")

    def _observe_execution(self, engine):
        transaction = self._pending
        aircraft = next((item for item in engine.manager.all()
                         if item.callsign == transaction["callsign"]), None)
        if aircraft is None:
            self._fail(transaction, "Aircraft disappeared before execution was observed")
            return
        if time.time() - transaction.get("execution_started_epoch", time.time()) > self.execution_timeout_seconds:
            transaction["state"] = "FAILED"
            transaction["error"] = "Execution was accepted but not observed before timeout"
            return
        params = transaction["parameters"] or {}
        observed = True
        if "altitude_ft" in params:
            observed &= abs(float(aircraft.altitude_ft) - float(params["altitude_ft"])) <= 100
        if "heading_deg" in params:
            observed &= abs((float(aircraft.heading_deg) - float(params["heading_deg"]) + 180) % 360 - 180) <= 3
        if "speed_kts" in params:
            observed &= abs(float(aircraft.speed_kts) - float(params["speed_kts"])) <= 5
        if "direct_node" in params:
            observed &= aircraft.assigned_node == str(params["direct_node"]).upper()
        if "runway" in params:
            if transaction["mode"] == "DEPARTURES":
                observed &= aircraft.departure_queue_state == "DEPARTED"
            elif transaction["mode"] == "TOWER":
                if transaction.get("intent") == "line_up":
                    observed &= aircraft.departure_queue_state in {
                        "LINE_UP_AUTHORIZED", "AWAITING_TAKEOFF_CLEARANCE"}
                elif transaction.get("intent") == "takeoff":
                    observed &= aircraft.departure_queue_state in {
                        "TAKEOFF_AUTHORIZED", "TAKEOFF_ROLL",
                        "DEPARTURE_ROUTE_ACTIVE", "DEPARTED"}
                else:
                    observed &= (aircraft.phase == "FINAL"
                                 or aircraft.departure_queue_state == "DEPARTED")
            else:
                observed &= aircraft.phase == "FINAL"
        if observed:
            transaction["execution"]["observed"] = True
            transaction["execution"]["observed_at"] = self._now()
            transaction["state"] = "EXECUTION_CONFIRMED"
            atc_communication.set_execution_status(transaction.get("command_id"),
                                                    "EXECUTION_CONFIRMED")

    @staticmethod
    def _execution_signature(aircraft):
        return (aircraft.target_altitude_ft, aircraft.target_heading_deg,
                aircraft.target_speed_kts, aircraft.target_node, aircraft.clearance.runway)

    @staticmethod
    def _missing_elements(transaction, transcript, callsign):
        number_words = {
            "ZERO": "0", "OH": "0", "ONE": "1", "TWO": "2", "THREE": "3",
            "FOUR": "4", "FIVE": "5", "SIX": "6", "SEVEN": "7",
            "EIGHT": "8", "NINE": "9",
        }
        normalized = re.sub(r"[^A-Z0-9]+", " ", transcript.upper()).split()
        normalized = [number_words.get(word, word) for word in normalized]
        # Spoken aviation numerals are commonly separate words ("one six zero").
        collapsed = []
        index = 0
        while index < len(normalized):
            if normalized[index].isdigit():
                digits = []
                while index < len(normalized) and normalized[index].isdigit():
                    digits.append(normalized[index])
                    index += 1
                collapsed.append("".join(digits))
            else:
                collapsed.append(normalized[index])
                index += 1
        normalized = collapsed
        text = " " + " ".join(normalized) + " "
        expanded_callsign = " ".join(
            number_words.get(character, character) for character in callsign.upper()
        )
        spaced_callsign = re.sub(r"([A-Z]+)([0-9]+)", r"\1 \2", callsign.upper())
        split_callsign = re.sub(
            r"([A-Z]+)([0-9]+)",
            lambda match: " ".join(match.group(1)) + " " + match.group(2),
            callsign.upper(),
        )
        required_groups = [[callsign, expanded_callsign, spaced_callsign, split_callsign]]
        for key, value in transaction["parameters"].items():
            if key == "altitude_ft":
                level = int(float(value)) // 100
                required_groups.append([str(int(float(value))), f"FL{level:03d}", str(level)])
            elif key == "heading_deg":
                required_groups.append([str(int(float(value))), str(int(float(value))) + " DEGREES"])
            elif key == "speed_kts":
                required_groups.append([str(int(round(float(value)))) + " KNOTS"])
            elif key in {"runway", "sid_id", "direct_node"}:
                alternatives = [str(value)]
                if key == "runway":
                    alternatives.append(f"RWY{value}")
                required_groups.append(alternatives)
        missing = []
        for alternatives in required_groups:
            def found(item):
                clean = re.sub(r"[^A-Z0-9]+", " ", str(item).upper()).split()
                phrase = " ".join(clean)
                if re.search(r"\b" + r"\s+".join(map(re.escape, clean)) + r"\b", text):
                    return True
                # Compare digit-only values with common spoken grouping.
                digits = "".join(clean)
                return digits.isdigit() and re.search(r"\b" + re.escape(digits) + r"\b", text)
            if not any(found(item) for item in alternatives):
                missing.append(" / ".join(alternatives))
        return missing

    @staticmethod
    def _validate_decision(decision, aircraft, mode):
        required = {"callsign", "instruction", "parameters", "reason", "confidence",
                    "expected_outcome", "assumptions", "context"}
        if set(decision) != required:
            raise ValueError("Decision fields do not match the required schema")
        if str(decision["callsign"]).upper() != aircraft.callsign.upper():
            raise ValueError("AI selected a different aircraft")
        if not isinstance(decision["instruction"], str) or not decision["instruction"].strip():
            raise ValueError("Instruction is empty")
        params = decision["parameters"]
        if not isinstance(params, dict) or not params or set(params) - {
                "altitude_ft", "heading_deg", "speed_kts", "direct_node", "runway", "sid_id"}:
            raise ValueError("Instruction parameters are invalid")
        if mode == "ARRIVALS" and aircraft.phase not in {"ARRIVAL", "FINAL"}:
            raise ValueError("Aircraft is no longer an arrival")
        if mode == "DEPARTURES" and aircraft.phase != "DEPARTURE":
            raise ValueError("Aircraft is no longer a departure")

    @staticmethod
    def _decision_prompt(situation):
        tower_rule = ""
        if situation.get("tower_intent"):
            runway = situation.get("active_runway", "27")
            tower_rule = (f" Because tower_intent is {situation['tower_intent']!r}, "
                          f"parameters MUST be exactly {{\"runway\": \"{runway}\"}}.")
        return ("You are AviAi's ATC operational decision-maker. Use the situation and constraints; "
                "select exactly one eligible_aircraft.callsign for this command; "
                "return exactly one JSON object with fields callsign, instruction, parameters, reason, "
                "confidence, expected_outcome, assumptions, context. parameters must contain only "
                "applicable keys among altitude_ft, heading_deg, speed_kts, direct_node, runway, sid_id."
                + tower_rule +
                " Never exceed listed constraints. If no change is needed, propose a maintain instruction "
                "with one explicit current parameter. Situation: " + json.dumps(situation))

    @staticmethod
    def _situation(engine, candidates, mode):
        active = engine.manager.all()
        candidate_ids = {id(item) for item in candidates}
        situation = {
            "mode": mode,
            "eligible_aircraft": [AtcOperations._aircraft_context(engine, item, mode)
                                  for item in candidates],
            "traffic": [{"callsign": item.callsign, "phase": item.phase,
                         "position": {"lat": item.lat, "lon": item.lon},
                         "altitude_ft": item.altitude_ft, "speed_kts": item.speed_kts,
                         "target_node": item.target_node}
                        for item in active if id(item) not in candidate_ids],
            "runway": engine.runway_manager.snapshot(),
        }
        if mode == "TOWER":
            from app.simulation.tower_runway_prediction import departure_availability
            queue = getattr(engine, "departure_queue", None)
            entry = queue.first() if queue is not None else None
            aircraft = entry.get("aircraft") if entry else None
            if aircraft is not None and aircraft in candidates and entry.get("state") == "AWAITING_TAKEOFF_CLEARANCE":
                situation["departure_runway_availability"] = departure_availability(engine, aircraft)
        return situation

    @staticmethod
    def _aircraft_context(engine, aircraft, mode):
        performance = AtcOperations._performance(aircraft)
        return {"callsign": aircraft.callsign, "type": aircraft.aircraft_type,
                "position": {"lat": aircraft.lat, "lon": aircraft.lon},
                "altitude_ft": aircraft.altitude_ft, "speed_kts": aircraft.speed_kts,
                "heading_deg": aircraft.heading_deg, "vertical_speed_fpm": aircraft.vertical_speed_fpm,
                "phase": aircraft.phase, "state": aircraft.state,
                "route": list(aircraft.route), "route_index": aircraft.route_index,
                "assigned_node": aircraft.assigned_node, "target_node": aircraft.target_node,
                "clearance": vars(aircraft.clearance),
                "flight_plan_cruise_altitude_ft": getattr(aircraft, "flight_plan_cruise_altitude_ft", None),
                "procedure": AtcOperations._procedure_context(engine, aircraft, mode),
                "constraints": {"max_cruise_altitude_ft": performance.get("max_cruise_altitude_ft"),
                                "max_speed_kts": performance.get("max_speed_kts")}}

    @staticmethod
    def _procedure_context(engine, aircraft, mode):
        is_departure = (mode == "DEPARTURES" or
                        (mode == "TOWER" and (
                            aircraft.phase == "DEPARTURE"
                            or getattr(aircraft, "departure_queue_state", None) is not None
                            or getattr(aircraft, "departure_route_id", None) is not None)))
        if is_departure:
            route = engine.departure_routes.get(getattr(aircraft, "departure_route_id", None), {})
            profile = getattr(aircraft, "departure_profile", None) or []
            return {"sid_id": route.get("route_id"), "sid_name": route.get("name"),
                    "waypoints": list(aircraft.route), "active_profile_restrictions": [
                        {key: row.get(key) for key in ("waypoint", "alt_ft", "ias_kt",
                                                       "pub_alt_constraint", "pub_speed_constraint")}
                        for row in profile if row.get("waypoint") == aircraft.target_node
                    ]}
        route = engine.arrival_routes.get(getattr(aircraft, "arrival_route_id", None), {})
        profiles = getattr(engine, "arrival_profiles", {}).get(
            getattr(aircraft, "arrival_route_id", None), {}
        )
        return {"star_id": getattr(aircraft, "arrival_route_id", None),
                "waypoints": list(aircraft.route),
                "active_restriction": profiles.get(aircraft.target_node),
                "approach_trigger": route.get("approach_trigger")}

    @staticmethod
    def _performance(aircraft):
        from app.aircraft.aircraft_type import get_aircraft_performance
        return get_aircraft_performance(aircraft.aircraft_type)

    @staticmethod
    def _eligible(aircraft, mode, intent=None):
        if mode == "ARRIVALS":
            return aircraft.phase == "ARRIVAL"
        if mode == "DEPARTURES":
            return (aircraft.phase == "DEPARTURE"
                    and getattr(aircraft, "departure_queue_state", None) == "DEPARTED")
        queue_state = getattr(aircraft, "departure_queue_state", None)
        if intent == "line_up":
            return queue_state == "HOLDING_AT_H10"
        if intent == "takeoff":
            return queue_state == "AWAITING_TAKEOFF_CLEARANCE"
        return (aircraft.phase == "FINAL" or queue_state in {
            "HOLDING_AT_H10", "AWAITING_TAKEOFF_CLEARANCE",
            "TAKEOFF_AUTHORIZED", "TAKEOFF_ROLL"})

    @staticmethod
    def _aircraft(engine, callsign):
        aircraft = next((item for item in engine.manager.all()
                         if item.callsign.upper() == str(callsign).upper()), None)
        if aircraft is None:
            raise ValueError(f"Aircraft {callsign} is not active")
        return aircraft

    def _require(self, transaction_id, event_id=None):
        transaction = self._pending
        if not transaction or transaction["transaction_id"] != transaction_id:
            raise ValueError("Transaction is not active")
        if event_id:
            self._seen_events.add(event_id)
            if len(self._seen_events) > 1000:
                self._seen_events.clear()
                self._event_results.clear()
        return transaction

    def _fail(self, transaction, reason):
        transaction["state"] = "FAILED"
        transaction["error"] = reason

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat()

    def _public(self, transaction):
        if transaction is None:
            return None
        return {key: value for key, value in transaction.items()
                if key not in {"future", "situation", "baseline", "started_epoch",
                               "started_monotonic"}} | {
                    "situation": transaction.get("situation")}

    def _trim(self):
        if len(self._transactions) > 200:
            del self._transactions[:-200]


atc_operations = AtcOperations()
