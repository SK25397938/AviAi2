from concurrent.futures import Future
import json
from unittest.mock import Mock

import pytest

from app.intelligence.mistral import client
from app.intelligence.mistral.controller import GroqController
from app.simulation import engine as engine_module
from app.simulation.engine import SimulationEngine
from app.simulation.holding_manager import HoldingManager
from tests.test_holding_adaptive import aircraft_for, load_holds


@pytest.fixture
def scenario(monkeypatch):
    hold = next(h for h in load_holds() if h["id"] == "H-GUTMU")
    engine = SimulationEngine.__new__(SimulationEngine)
    engine.holding_manager = HoldingManager([hold])
    engine.arrival_routes = {}
    engine._last_separation_event_at = {}
    engine.ai_decision_log = []
    aircraft = [aircraft_for(hold)[0] for _ in range(2)]
    for index, ac in enumerate(aircraft):
        ac.callsign = ["A", "B"][index]
        ac.route_index = ac.route.index(hold["trigger_waypoint"])
        ac.heading_deg = [90, 270][index]
        ac.vertical_speed_fpm = 0
        ac.lon += index * .10
    controller = GroqController()
    future = Future()
    submit = Mock(return_value=future)
    monkeypatch.setattr(controller._executor, "submit", submit)
    monkeypatch.setattr(client, "client", object())
    monkeypatch.setattr(engine_module, "mistral_controller", controller)
    return engine, aircraft, controller, future, submit


def tick(scene):
    engine, aircraft, *_ = scene
    engine._enforce_predictive_separation(aircraft)


def respond(scene, choice):
    tick(scene)
    scene[3].set_result(json.dumps(dict(choice=choice, reason="Traffic spacing")))
    tick(scene)
    return scene[0].ai_decision_log[0]


def test_hold_either_aircraft_and_duplicate_ticks(scenario):
    engine, aircraft, _, _, submit = scenario
    tick(scenario)
    tick(scenario)
    assert submit.call_count == 1
    assert not engine.holding_manager.active_holding_routes()
    row = respond(scenario, "HOLD B H-GUTMU 12000 220 2")
    assert (row["decision"], row["decision_source"]) == ("HOLD", "Groq")
    tick(scenario)
    assert engine.holding_manager.holding_occupancy("H-GUTMU") == 1
    assert engine.holding_manager.state_for(aircraft[1])["requested_circuits"] == 2


@pytest.mark.parametrize("choice", ["HOLD X H-GUTMU 12000 220 1", "HOLD B UNKNOWN 12000 220 1",
    "HOLD B H-GUTMU 12345 220 1", "HOLD B H-GUTMU 12000 800 1", "WAIT", None])
def test_invalid_recommendation(scenario, choice):
    row = respond(scenario, choice)
    assert row["decision_source"] == "deterministic_fallback"
    assert "Invalid AI response" in row["fallback_reason"]
    assert not scenario[0].holding_manager.active_holding_routes()


@pytest.mark.parametrize("action", ["SPEED_ADJUST", "WAIT", "ALTITUDE_SEPARATION"])
def test_other_maneuvers(scenario, action):
    if action == "WAIT":
        scenario[1][1].altitude_ft += 2000
        scenario[1][1].target_altitude_ft = scenario[1][1].altitude_ft
    row = respond(scenario, action)
    assert (row["decision"], row["decision_source"]) == (action, "Groq")


@pytest.mark.parametrize("change", ["stale", "timeout", "capacity"])
def test_live_revalidation_and_timeout(scenario, change, monkeypatch):
    engine, aircraft, controller, future, _ = scenario
    tick(scenario)
    manager = engine.holding_manager
    assert manager.holding_occupancy("H-GUTMU") == 0
    before = manager.safe_holding_levels(aircraft[0], "H-GUTMU")
    assert before
    if change == "timeout":
        next(iter(controller._operational_pending.values()))["started"] -= 100
    else:
        if change == "capacity":
            monkeypatch.setattr(engine.holding_manager, "has_capacity", lambda rid: False)
        else:
            aircraft[1].heading_deg -= 20
        future.set_result(json.dumps(dict(choice="HOLD B H-GUTMU 12000 220 1", reason="Spacing")))
    tick(scenario)
    row = engine.ai_decision_log[0]
    assert row["decision_source"] == "deterministic_fallback"
    assert ("timed out" if change == "timeout" else "stale") in row["fallback_reason"]
    assert not engine.holding_manager.active_holding_routes()
    assert manager.safe_holding_levels(aircraft[0], "H-GUTMU") == before


def test_emergency_preempts_pending_and_disappearance_cancels(scenario):
    engine, aircraft, controller, future, submit = scenario
    tick(scenario)
    aircraft[1].lon = aircraft[0].lon
    tick(scenario)
    assert engine.ai_decision_log[0]["decision"] == "ALTITUDE_SEPARATION"
    assert future.cancelled()
    assert submit.call_count == 1
    engine._enforce_predictive_separation([])
    assert not controller._operational_pending
    assert not engine._predictive_commits
