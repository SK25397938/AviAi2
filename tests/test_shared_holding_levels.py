from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from app.intelligence.mistral.controller import GroqController
from app.simulation.engine import SimulationEngine
from app.simulation.holding_manager import HoldingManager
from tests.test_holding_adaptive import aircraft_for, load_holds


ROUTES = {route["id"]: route for route in load_holds()}


def plane(route, callsign, altitude):
    ac = aircraft_for(route)[0]
    ac.callsign = callsign
    ac.altitude_ft = ac.target_altitude_ft = altitude
    return ac


@pytest.mark.parametrize("rid", sorted(ROUTES))
def test_simultaneous_assignments_and_occupied_level(rid):
    route = ROUTES[rid]
    manager = HoldingManager([route])
    barrier = Barrier(2)

    def activate(level):
        ac = plane(route, str(level), level)
        barrier.wait(timeout=5)
        assert manager.apply_holding_route(ac, rid, preferred_level_ft=level)["success"]
        return ac.holding_altitude_ft

    with ThreadPoolExecutor(2) as pool:
        levels = list(pool.map(activate, [12000, 14000]))
    assert levels[1] - levels[0] >= SimulationEngine.MIN_VERTICAL_SEPARATION_FT
    assert not manager.apply_holding_route(plane(route, "THIRD", 12000), rid,
                                           preferred_level_ft=12000)["success"]


def test_competing_groq_responses_same_aktod_level():
    route = ROUTES["H-AKTOD"]
    manager = HoldingManager([route])
    barrier = Barrier(2)

    def commit(callsign):
        ac = plane(route, callsign, 14000)
        conflict = dict(aircraft=[ac, plane(route, "OTHER" + callsign, 18000)], waypoint="AKTOD")
        choice = dict(callsign=callsign, holding_route_id=route["id"], holding_fix="AKTOD",
                      rejoin_node=manager.expected_rejoin_node(ac, route["id"]), altitude=14000,
                      speed=220, hold_circuits=1)
        barrier.wait(timeout=5)
        try:
            GroqController._apply_model_hold(choice, conflict, manager)
        except ValueError as exc:
            assert "safe holding level" in str(exc)
            return False
        return True

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(commit, ["ONE", "TWO"])) == [False, True]


def test_fix_scope_and_release_after_failed_activation(monkeypatch):
    routes = [ROUTES["H-GUTMU"], ROUTES["H-DOBVU"]]
    manager = HoldingManager(routes)
    for route in routes:
        ac = plane(route, route["fix"], 12000)
        assert manager.apply_holding_route(ac, route["id"], preferred_level_ft=12000)["success"]
    assert manager.cancel_holding_route(ac)["success"]
    ac = plane(route, "NEW", 12000)
    original = ac.route
    with monkeypatch.context() as m:
        def fail(_):
            raise RuntimeError("assignment interrupted")
        m.setattr(ac, "assign_speed", fail)
        with pytest.raises(RuntimeError, match="assignment interrupted"):
            manager.apply_holding_route(ac, route["id"], preferred_level_ft=12000)
    assert ac.route is original
    assert not manager.has_active_holding_route(ac)
    assert manager.apply_holding_route(ac, route["id"], preferred_level_ft=12000)["success"]


def test_target_spacing_with_slow_transitions_and_performance_limit(monkeypatch):
    route = ROUTES["H-BB263-SYN"]
    manager = HoldingManager([route])
    ac = plane(route, "FIRST", 14000)
    assert manager.apply_holding_route(ac, route["id"], preferred_level_ft=14000)["success"]
    other = plane(route, "SECOND", 10000)
    # Different configured levels must still satisfy the actual separation threshold.
    monkeypatch.setattr(manager, "MIN_VERTICAL_SEPARATION_FT", 2100)
    assert manager.safe_holding_levels(other, route["id"]) == []
    assert not manager.apply_holding_route(other, route["id"])["success"]
    monkeypatch.setattr(manager, "MIN_VERTICAL_SEPARATION_FT", 1000)
    monkeypatch.setattr("app.simulation.holding_manager.get_aircraft_performance",
                        lambda _: {"max_cruise_altitude_ft": 12500})
    assert manager.safe_holding_levels(other, route["id"]) == [12000]
    assert manager.apply_holding_route(other, route["id"])["success"]
    assert other.holding_altitude_ft == 12000

def test_slow_vertical_capture_cannot_share_target_after_prediction_horizon():
    route = ROUTES["H-GUTMU"]
    manager = HoldingManager([route])
    first = plane(route, "UPPER", 14000)
    assert manager.apply_holding_route(first, route["id"], preferred_level_ft=14000)["success"]
    slow = plane(route, "CLIMB", 10000)
    slow.target_vertical_speed_fpm = 1
    assert 14000 not in manager.safe_holding_levels(slow, route["id"])
    assert not manager.apply_holding_route(slow, route["id"], preferred_level_ft=14000)["success"]


def test_concurrent_circuit_reassignments_recheck_after_advice():
    route = ROUTES["H-GUTMU"]
    manager = HoldingManager([route])
    barrier = Barrier(2)
    aircraft = [plane(route, "LOW", 12000), plane(route, "HIGH", 16000)]
    for ac in aircraft:
        assert manager.apply_holding_route(ac, route["id"], preferred_level_ft=ac.altitude_ft)["success"]
        state = manager.state_for(ac)
        state["completed_circuits"] = 1
        ac.route_index = state["next_circuit_end_index"]

    def decide(*_):
        barrier.wait(timeout=5)
        return {"choice": "14000", "level_ft": 14000}

    def change(ac):
        manager.complete_holding_circuit(ac, lambda _: False, decide)
        return ac.holding_altitude_ft

    with ThreadPoolExecutor(2) as pool:
        levels = list(pool.map(change, aircraft))
    assert levels.count(14000) == 1
    assert abs(levels[0] - levels[1]) >= SimulationEngine.MIN_VERTICAL_SEPARATION_FT


def test_deterministic_conflict_fallback_respects_active_bb263_level():
    route = ROUTES["H-BB263-SYN"]
    manager = HoldingManager([route])
    first = plane(route, "FIRST", 12000)
    second = plane(route, "SECOND", 14000)
    assert manager.apply_holding_route(first, route["id"], preferred_level_ft=12000)["success"]
    conflict = dict(waypoint=route["fix"], trailing_callsign=second.callsign, aircraft=[first, second])
    GroqController._apply_deterministic_hold(conflict, manager)
    assert second.holding_altitude_ft == 14000

@pytest.mark.parametrize("commanded_rate", [0, 10, -100])
def test_slow_or_stalled_upper_aircraft_blocks_lower_climb(commanded_rate):
    route = ROUTES["H-GUTMU"]
    manager = HoldingManager([route])
    upper = plane(route, "UPPER", 11000)
    lower = plane(route, "LOWER", 9000)
    assert manager.apply_holding_route(upper, route["id"], preferred_level_ft=14000)["success"]
    upper.target_vertical_speed_fpm = commanded_rate
    assert not manager.apply_holding_route(lower, route["id"], preferred_level_ft=12000)["success"]


def test_failed_circuit_reassignment_retains_original_clearance(monkeypatch):
    route = ROUTES["H-GUTMU"]
    manager = HoldingManager([route])
    ac = plane(route, "LOW", 12000)
    assert manager.apply_holding_route(ac, route["id"], preferred_level_ft=12000)["success"]
    state = manager.state_for(ac)
    state["completed_circuits"] = 1
    ac.route_index = state["next_circuit_end_index"]
    ac.clearance.altitude_ft = 12000

    def fail(level):
        ac.target_altitude_ft = ac.clearance.altitude_ft = level
        raise RuntimeError("clearance interrupted")

    monkeypatch.setattr(ac, "assign_altitude", fail)
    with pytest.raises(RuntimeError, match="clearance interrupted"):
        manager.complete_holding_circuit(ac, lambda _: False, lambda *_: {"level_ft": 14000})
    assert state["target_holding_level_ft"] == state["assigned_holding_level_ft"] == 12000
    assert ac.holding_altitude_ft == ac.target_altitude_ft == ac.clearance.altitude_ft == 12000

def test_interrupted_geometry_install_releases_partial_references():
    route = ROUTES["H-GUTMU"]
    ac, graph, _ = aircraft_for(route)
    from tests.test_holding_adaptive import TestGraph
    graph = TestGraph({})
    add = graph.add_node

    def fail_second(name, lat, lon):
        if graph.nodes:
            raise RuntimeError("geometry interrupted")
        add(name, lat, lon)

    graph.add_node = fail_second
    manager = HoldingManager([route], graph)
    with pytest.raises(RuntimeError, match="geometry interrupted"):
        manager.apply_holding_route(ac, route["id"])
    assert not graph.nodes and not manager._temporary_node_references
    assert not manager.has_active_holding_route(ac)


@pytest.mark.parametrize("candidate,minimum,seconds", [(12000, 3400, 20), (14000, 3000, 100),
                                                       (16000, 2000, 180), (18000, 0, 260)])
def test_aktod_explicit_climb_coordinates_all_levels(candidate, minimum, seconds):
    route = ROUTES["H-AKTOD"]
    manager = HoldingManager([route])
    occupant = plane(route, "UPPER", 15000)
    applicant = plane(route, "LOWER", 11500)
    assert manager.apply_holding_route(occupant, route["id"], preferred_level_ft=18000)["success"]
    occupant.vertical_speed_fpm = occupant.target_vertical_speed_fpm = 1200
    row = next(r for r in manager.holding_level_diagnostics(applicant, route)
               if r["candidate_ft"] == candidate)
    check, = row["traffic"]
    assert check["callsign"] == "UPPER"
    assert (check["minimum_separation_ft"], check["seconds_to_minimum"]) == (minimum, seconds)
    assert row["reserved"] == (candidate == 18000)
    assert manager.apply_holding_route(applicant, route["id"],
                                       preferred_level_ft=candidate)["success"] == (candidate != 18000)
