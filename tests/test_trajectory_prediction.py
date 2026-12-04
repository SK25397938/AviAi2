import copy
import json
from concurrent.futures import Future
from types import SimpleNamespace

import pytest
from app.navigation.vectoring import heading_between
from app.simulation.trajectory_prediction import _BearingToFix

from app.simulation.clock import SimulationClock
from app.simulation.manager import AircraftManager
from app.simulation.physics import move_aircraft
from app.simulation.spawn import spawn_aircraft
from app.simulation.trajectory_prediction import (
    PredictionConfig, PredictionCoordinator, capture, predict, rollout, sample,
)


def test_cached_fix_bearings_match_navigation_exactly():
    positions = [(0, 0), (19.0887, 72.8679), (89.99, 179.99), (-89.99, -179.99)]
    for target in positions:
        bearing = _BearingToFix(*target)
        for position in positions:
            assert bearing.from_position(*position) == heading_between(*position, *target)


@pytest.fixture
def scenario():
    ac = spawn_aircraft("TEST1", "A320", 0, 0)
    ac.heading_deg = ac.target_heading_deg = 90
    ac.speed_kts = ac.target_speed_kts = 360
    engine = SimpleNamespace(manager=AircraftManager(), arrival_routes={},
        graph=SimpleNamespace(nodes={"A": {"lat": 0, "lon": 0},
                                     "B": {"lat": 0, "lon": 1 / 60},
                                     "C": {"lat": 0, "lon": 2 / 60}}),
        holding_manager=SimpleNamespace(state_for=lambda _: None, holding_routes=[]))
    engine.manager.add(ac)
    return engine, ac


def run(engine, ac, horizon=60):
    return rollout(capture(engine, ac, "lifetime"), PredictionConfig(horizon, 5))


def test_detached_fixed_command_physics(scenario):
    engine, ac = scenario
    ac.heading_deg, ac.target_heading_deg = 355, 12
    ac.assign_speed(320)
    ac.assign_altitude(ac.altitude_ft - 75)
    ac.target_vertical_speed_fpm = -800
    ac.star_vertical_guidance = {"nested": {"list": [1]}}
    original = copy.deepcopy(vars(ac))
    forecast = run(engine, ac)
    assert vars(ac) == original
    assert forecast["status"] == "complete"
    expected = copy.deepcopy(ac)
    for t in range(61):
        if t % 5 == 0:
            assert forecast["samples"][t // 5] == sample(expected, t)
        move_aircraft(expected, 1)
    assert expected.heading_deg == 12 and expected.speed_kts == 320
    assert expected.altitude_ft == expected.target_altitude_ft


@pytest.mark.parametrize("phase", ["DEPARTURE", "ARRIVAL", "CRUISE", "FINAL"])
def test_phase_routes_and_eta(scenario, phase):
    engine, ac = scenario
    ac.phase = phase
    ac.assign_route(["A", "B", "C"])
    if phase == "ARRIVAL":
        ac.route_index = 1
        ac.arrival_route_id = "STAR"
        engine.arrival_routes["STAR"] = {"approach_trigger": "C"}
    if phase == "FINAL":
        ac.approach_index = 0
        engine.approach_ai = SimpleNamespace(approach_points=[
            dict(id=k, latitude=0, longitude=engine.graph.nodes[k]["lon"], altitude_ft=9000)
            for k in ("B", "C")], _get_speed=lambda *_: None)
    before = copy.deepcopy(vars(ac))
    forecast = run(engine, ac)
    events = forecast["waypoint_events"]
    assert [e["fix_id"] for e in events] == ["B", "C"]
    assert abs(events[0]["eta_offset_s"] - 10) <= 2
    assert abs(events[1]["eta_offset_s"] - 20) <= 2
    assert vars(ac) == before
    assert forecast["status"] == "partial"


def test_observe_hold_until_known_boundary(scenario):
    engine, ac = scenario
    ac.assign_route(["A", "B", "B", "C"])
    hold = dict(holding_waypoints=[{"name": "B"}], rejoin_waypoint="B",
                next_circuit_end_index=2, original_route=["A", "C"])
    engine.holding_manager.state_for = lambda _: hold
    original = copy.deepcopy(hold)
    forecast = run(engine, ac)
    assert forecast["termination_reason"] == "hold_release_undetermined"
    assert [(e["fix_id"], e["leg_index"]) for e in forecast["waypoint_events"]] == [("B", 1), ("B", 2)]
    assert "continuation_conditional_on_release" in forecast["quality"]["quality_flags"]
    assert original == hold and ac.route_index == 0


def test_staged_missing_node_and_direct_to(scenario):
    engine, ac = scenario
    ac.departure_queue_state, ac.speed_kts = "QUEUED", 0
    assert run(engine, ac)["status"] == "stationary"
    ac.departure_queue_state, ac.speed_kts = None, 360
    ac.assign_route(["A", "B", "UNKNOWN"])
    f = run(engine, ac)
    assert f["status"] == "partial" and f["quality"]["missing_fields"]
    ac.target_node = ac.clearance.direct_node = "C"
    assert run(engine, ac)["termination_reason"] == "direct_to_continuation_unknown"
    ac.lat = float("nan")
    coordinator = PredictionCoordinator(executor=ManualExecutor())
    coordinator.observe(engine, None, "now")
    coordinator.executor.finish()
    assert coordinator.latest()["aircraft"][0]["status"] == "unavailable"
    coordinator.close()


class ManualExecutor:
    def __init__(self):
        self.jobs = []

    def submit(self, fn, fleet):
        future = Future()
        self.jobs.append((future, fleet))
        return future

    def finish(self):
        future, fleet = self.jobs[-1]
        future.set_result(predict(fleet))

    def shutdown(self, **kwargs):
        pass


def test_fleet_generations_failure_reuse_and_shutdown(scenario):
    engine, ac = scenario
    executor = ManualExecutor()
    coordinator = PredictionCoordinator(PredictionConfig(10), executor)
    observe = lambda: coordinator.observe(engine, "session", "now")
    observe()
    old, old_input = executor.jobs[0]
    observe()
    observe()
    assert len(executor.jobs) == 1 and coordinator.pending.tick == 3
    executor.finish()
    assert coordinator.latest() is None and len(executor.jobs) == 2
    executor.finish()
    assert coordinator.latest()["source_tick"] == 3
    coordinator._finished(old, old_input)
    assert coordinator.latest()["source_tick"] == 3
    old_id = coordinator.latest()["aircraft"][0]["aircraft_id"]
    engine.manager.aircraft[:] = [copy.deepcopy(ac), copy.deepcopy(ac)]
    observe()
    assert coordinator.latest() is None
    executor.finish()
    ids = {r["aircraft_id"] for r in coordinator.latest()["aircraft"]}
    assert len(ids) == 2 and old_id not in ids
    observe()
    coordinator.reset(engine)
    executor.finish()
    assert coordinator.latest() is None
    observe()
    executor.jobs[-1][0].set_exception(RuntimeError("synthetic worker failure"))
    observe()
    executor.finish()
    assert coordinator.latest()["source_tick"] == 2
    coordinator.close()
    observe()
    assert coordinator.latest() is None


@pytest.mark.parametrize("speed", [1, 2, 4])
def test_clock_cadence_and_catchup(scenario, monkeypatch, speed):
    engine, _ = scenario
    executor = ManualExecutor()
    coordinator = PredictionCoordinator(PredictionConfig(10), executor)
    now = [10.]
    monkeypatch.setattr("app.simulation.clock.time.monotonic", lambda: now[0])
    clock = SimulationClock()
    clock.start()
    clock.set_speed(speed)
    advance = lambda: clock.advance(lambda dt: coordinator.observe(engine, None, clock.get_time().isoformat()))
    now[0] += 2
    advance()
    assert coordinator.tick == speed * 2
    clock.pause()
    now[0] += 10
    advance()
    assert coordinator.tick == speed * 2
    clock.resume()
    now[0] += 1
    advance()
    assert coordinator.tick == speed * 3
    coordinator.close()


def test_configured_hold_uses_live_geometry_without_operational_calls(monkeypatch):
    from app.simulation.engine import SimulationEngine
    from app.intelligence.mistral.controller import groq_controller
    engine = SimulationEngine(session_mode="TEST")
    definition = engine.holding_routes[0]
    route_id = str(definition["source_routes"][0])
    route = engine.arrival_routes[route_id]
    trigger = definition["trigger_waypoint"]
    fix = engine.graph.nodes[trigger]
    ac = spawn_aircraft("HOLD-TEST", "A320", fix["lat"], fix["lon"])
    ac.assign_route([p["name"] for p in route["waypoints"]])
    ac.route_index = ac.route.index(trigger)
    ac.assigned_node = ac.target_node = trigger
    ac.arrival_route_id = route_id
    ac.heading_deg, ac.speed_kts, ac.altitude_ft = 86, 210, 9000
    manager = engine.holding_manager
    manager.route_continuation_validator = lambda *_: True
    assert manager.apply_holding_route(ac, definition["id"], required_delay_seconds=0)["success"]
    # The full racetrack can exceed ten minutes. Start on the inbound leg.
    boundary = manager.state_for(ac)["next_circuit_end_index"]
    ac.route_index = boundary - 1
    ac.assigned_node, ac.target_node = ac.route[boundary-1:boundary+1]
    ac.clearance.direct_node = ac.target_node
    ac.lat = engine.graph.nodes[ac.assigned_node]["lat"]
    ac.lon = engine.graph.nodes[ac.assigned_node]["lon"]
    ac.heading_deg = definition["inbound_course_true"]
    def forbidden(*args, **kwargs):
        pytest.fail("Forecast invoked an operational component")
    for obj, name in [(groq_controller, "operational_choice"), (engine.guidance, "update"),
                      (manager, "complete_holding_circuit"), (engine.instructions, "issue"),
                      (engine.aircraft_db, "upsert")]:
        monkeypatch.setattr(obj, name, forbidden)
    before = copy.deepcopy((vars(ac), engine.graph.nodes, engine.approach_reservations,
                            engine.ai_decision_log, engine.instructions.latest()))
    hold = manager.state_for(ac)
    result = run(engine, ac, 600)
    assert result["termination_reason"] == "hold_release_undetermined"
    assert result["waypoint_events"][-1]["leg_index"] == hold["next_circuit_end_index"]
    assert hold["completed_circuits"] == 0
    assert before == (vars(ac), engine.graph.nodes, engine.approach_reservations,
                      engine.ai_decision_log, engine.instructions.latest())
