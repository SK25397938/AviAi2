from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.simulation.atc_operations import AtcOperations
from app.simulation.engine import SimulationEngine


def _future_for(function, *args, **kwargs):
    future = Future()
    try:
        future.set_result(function(*args, **kwargs))
    except Exception as error:
        future.set_exception(error)
    return future


class _Communication:
    @staticmethod
    def frequency_for(_aircraft):
        return "TOWER"

    @staticmethod
    def record_transaction_command(_transaction, _aircraft):
        return None

    @staticmethod
    def set_execution_status(_command_id, _status):
        return None

    @staticmethod
    def cancel_command(_command_id):
        return None


def _decision(callsign):
    return {
        "callsign": callsign,
        "instruction": f"{callsign}, runway 27, line up and wait",
        "parameters": {"runway": "27"},
        "reason": "Runway and traffic checks are clear",
        "confidence": 0.99,
        "expected_outcome": "Safe Tower operation",
        "assumptions": [],
        "context": {},
    }


def _setup_departure(monkeypatch, state="HOLDING_AT_H10"):
    engine = SimulationEngine(session_mode="TEST", session_id="auto-tower-test")
    entry = engine.add_manual_departure("A320", next(iter(engine.departure_routes)))
    engine._stage_next_departure()
    aircraft = entry["aircraft"]
    engine._tower_taxi_route = lambda _aircraft, _destination: [1, 2]
    entry["state"] = state
    aircraft.departure_queue_state = state
    if state == "HOLDING_AT_H10":
        aircraft.state = state
    else:
        n1 = next(node for node in engine.tower_operational_graph["nodes"]
                  if node["id"] == "N1_910")
        aircraft.lat, aircraft.lon = n1["lat"], n1["lon"]
        aircraft.state = "LINE_UP"
        aircraft.tower_waiting_at_n1_910 = True
    ops = AtcOperations()
    ops._executor.submit = _future_for
    provider = SimpleNamespace(api_key="configured", model="gemini-test",
                               decide=lambda _payload: _decision(aircraft.callsign))
    monkeypatch.setattr("app.simulation.atc_operations.atc_communication", _Communication())
    monkeypatch.setattr("app.simulation.atc_operations.atc_orchestrator.provider", provider)
    monkeypatch.setattr(
        "app.simulation.atc_operations.groq_client.generate_atc_decision_with_diagnostics",
        lambda _prompt: (None, [{"provider": "Groq", "model": "groq-test",
                                 "outcome": "skipped"}]),
    )
    return engine, entry, aircraft, ops


def _close(engine):
    for resource in (engine.aircraft_db, engine.traffic_manager.db, engine.scheduler.db):
        resource.close()


def test_test_mode_automatically_dispatches_line_up(monkeypatch):
    engine, entry, aircraft, ops = _setup_departure(monkeypatch)
    try:
        def authorize_lineup(callsign):
            assert callsign == aircraft.callsign
            entry["state"] = "LINE_UP_AUTHORIZED"
            aircraft.departure_queue_state = "LINE_UP_AUTHORIZED"
            aircraft.state = "LINE_UP_AUTHORIZED"
            return True, "line-up clearance issued"

        engine.tower_line_up = Mock(side_effect=authorize_lineup)
        started = ops.advance_test_tower(engine)
        assert started["intent"] == "line_up"
        dispatched = ops.advance_test_tower(engine)
        assert dispatched["state"] == "EXECUTING"
        assert dispatched["validation"]["method"] == "AUTONOMOUS_TEST"
        assert dispatched["readback"] is None
        engine.tower_line_up.assert_called_once_with(aircraft.callsign)
        confirmed = ops.advance_test_tower(engine)
        assert confirmed["state"] == "EXECUTION_CONFIRMED", confirmed.get("error")
    finally:
        _close(engine)


def test_autonomous_tower_accepts_verified_h10_to_n1_910_route(monkeypatch):
    engine, entry, aircraft, ops = _setup_departure(monkeypatch)
    try:
        engine.__dict__.pop("_tower_taxi_route", None)
        route = engine._tower_taxi_route(aircraft, "RUNWAY")
        assert route[0] == engine.taxi_holding_points["H10"]
        assert route[-1] == 910
        assert AtcOperations._autonomous_tower_safe(
            engine, entry, aircraft, "line_up")
    finally:
        _close(engine)


def test_manual_tower_transaction_in_test_mode_is_also_autonomous(monkeypatch):
    engine, _entry, aircraft, ops = _setup_departure(monkeypatch)
    try:
        transaction = ops.start(engine, aircraft.callsign, "TOWER", "line_up")
        assert transaction["autonomous"] is True
    finally:
        _close(engine)


def test_test_mode_automatically_issues_takeoff_clearance_at_n1_910(monkeypatch):
    engine, entry, aircraft, ops = _setup_departure(
        monkeypatch, "AWAITING_TAKEOFF_CLEARANCE")
    try:
        started = ops.advance_test_tower(engine)
        assert started["intent"] == "takeoff"
        dispatched = ops.advance_test_tower(engine)
        assert dispatched["state"] == "EXECUTING"
        assert dispatched["readback"] is None
        assert entry["state"] == "TAKEOFF_AUTHORIZED"
        assert aircraft.state == "TAKEOFF_AUTHORIZED"
        assert engine.runway_manager.owner == aircraft.callsign
        confirmed = ops.advance_test_tower(engine)
        assert confirmed["state"] == "EXECUTION_CONFIRMED", confirmed.get("error")
    finally:
        _close(engine)


def test_autonomous_tower_waits_for_occupied_runway(monkeypatch):
    engine, _entry, _aircraft, ops = _setup_departure(monkeypatch)
    try:
        engine.runway_manager.acquire("ARR1", "ARRIVAL")
        submit = Mock(wraps=ops._executor.submit)
        ops._executor.submit = submit
        assert ops.advance_test_tower(engine) is None
        submit.assert_not_called()
    finally:
        _close(engine)


def test_autonomous_tower_waits_for_approaching_arrival(monkeypatch):
    engine, _entry, aircraft, ops = _setup_departure(monkeypatch)
    try:
        arrival = SimpleNamespace(
            callsign="ARR1", phase="FINAL", lat=engine.runway.threshold_lat,
            lon=engine.runway.threshold_lon, approach_complete=False,
            separation_status=None,
        )
        engine.manager.add(arrival)
        submit = Mock(wraps=ops._executor.submit)
        ops._executor.submit = submit
        assert ops.advance_test_tower(engine) is None
        submit.assert_not_called()
        assert entry_state(engine, aircraft) == "HOLDING_AT_H10"
    finally:
        _close(engine)


def test_autonomous_tower_waits_during_critical_separation_conflict(monkeypatch):
    engine, _entry, aircraft, ops = _setup_departure(monkeypatch)
    try:
        aircraft.separation_status = "CRITICAL CONFLICT"
        submit = Mock(wraps=ops._executor.submit)
        ops._executor.submit = submit
        assert ops.advance_test_tower(engine) is None
        submit.assert_not_called()
    finally:
        _close(engine)


def test_autonomous_tower_does_not_bypass_missing_verified_taxi_route(monkeypatch):
    engine, entry, _aircraft, ops = _setup_departure(monkeypatch)
    try:
        engine._tower_taxi_route = lambda _aircraft, _destination: []
        submit = Mock(wraps=ops._executor.submit)
        ops._executor.submit = submit
        assert ops.advance_test_tower(engine) is None
        submit.assert_not_called()
        assert entry["last_wait_reason"] == "no configured taxi route to runway entry"
    finally:
        _close(engine)


def test_autonomous_tower_holds_queue_priority_to_first_departure(monkeypatch):
    engine, entry, aircraft, ops = _setup_departure(monkeypatch)
    try:
        second = engine.departure_queue.add(
            {"callsign": "SECOND", "aircraft_type": "A320"},
            engine.departure_routes[entry["route_id"]], source="TEST_AUTO")
        assert second is not None
        started = ops.advance_test_tower(engine)
        assert started["candidate_callsigns"] == [aircraft.callsign]
        assert engine.departure_queue.first()["callsign"] == aircraft.callsign
    finally:
        _close(engine)


def test_provider_failure_withholds_clearance_and_retries_after_cooldown(monkeypatch):
    engine, entry, aircraft, ops = _setup_departure(monkeypatch)
    try:
        provider = SimpleNamespace(
            api_key="configured", model="gemini-test",
            decide=lambda _payload: (_ for _ in ()).throw(TimeoutError("Gemini unavailable")),
        )
        monkeypatch.setattr("app.simulation.atc_operations.atc_orchestrator.provider", provider)
        monkeypatch.setattr(
            "app.simulation.atc_operations.groq_client.generate_atc_decision_with_diagnostics",
            lambda _prompt: (None, [{"provider": "Groq", "model": "groq-test",
                                     "outcome": "errored", "error": "offline"}]),
        )
        ops.autonomous_retry_seconds = 60
        ops.advance_test_tower(engine)
        failed = ops.advance_test_tower(engine)
        assert failed["state"] == "FAILED"
        assert "Tower provider failure" in failed["error"]
        assert failed["fallback_attempted"] is True
        assert entry["state"] == "HOLDING_AT_H10"
        assert aircraft.state == "HOLDING_AT_H10"
        future = ops._pending["future"]
        assert future.done()
        assert ops.advance_test_tower(engine)["transaction_id"] == failed["transaction_id"]
    finally:
        _close(engine)


def test_simulation_update_advances_autonomous_tower_only_in_test_mode(monkeypatch):
    from app.simulation.world import SimulationWorld

    world = SimulationWorld.__new__(SimulationWorld)
    world.session_mode = "TEST"
    world.session_id = "test-session"
    world._engine = SimpleNamespace(session_mode="TEST", update=Mock())
    world.predictions = SimpleNamespace(observe=Mock())
    tick = Mock()
    monkeypatch.setattr("app.simulation.world.atc_operations.advance_test_tower", tick)
    monkeypatch.setattr("app.simulation.world.simulation_clock.get_time",
                        lambda: SimpleNamespace(isoformat=lambda: "test-time"))

    world.update(0.1)
    tick.assert_called_once_with(world.engine)
    world.engine.update.assert_called_once_with(0.1)

    world.session_mode = "NORMAL"
    tick.reset_mock()
    world.update(0.1)
    tick.assert_not_called()


def entry_state(engine, aircraft):
    entry = engine.departure_queue.first()
    assert entry["callsign"] == aircraft.callsign
    return entry["state"]
